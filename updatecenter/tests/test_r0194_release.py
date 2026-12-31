"""Immutable r0194 release contract: audio-gap captures and encoder diagnostics that leave the streams alone, from r0193."""

import hashlib
import json
import re
import subprocess
from unittest.mock import Mock

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import SimpleTestCase, TransactionTestCase

from . import test_r0193_release as previous
from .test_r0167_release import active_policy
from isadoraair_updater import release as trusted_release
from isadoraair_updater.chain import SinglePassRepository
from isadoraair_updater.executor import Executor, _strict_probe
from isadoraair_updater.migration_authorization import load_plan_authorizations
from isadoraair_updater.process import CommandRunner

from library.services.engine_restart_safety import plan_restarts_engine
from monitoring.services.release_status import installed_release_id
from updatecenter import cross_check, manifest as application_manifest, planner
from updatecenter.management.commands.updatecenter_probe import build_probe_payload


ROOT, git, repository, base = previous.ROOT, previous.git, previous.repository, previous.base
raw, changes = previous.raw, previous.changes
# The r0193 release commit (published main).
R0193 = "ed02d51238d867f421465b68495934276dc108ea"
R0193_TREE = "cdda66067513a77d8d702c14150cfd5c778f7f45"
# The engineering commits, newest first. The first, the direct parent, is the accepted candidate.
REVIEWED = ("9917aa3fcd72e71ac728bbe823f1549ed840826d",
            "6d3fa60f165c38aa1bb465c7a11828080b463ea0",
            "59be7ffb900bf5844fcf567874ccf13fadf4f869",
            "6b0af01defef6b2651378bab474bc2268a378e8d",
            "e24f47494424964584cab18ab9bb59985802f516",
            "b4d4e4f8d47a51581cf718093d8df46c8ff00470")
ACCEPTED_TREE = "803584499ca2a36ba1abc1998ca2ee07b512e4ae"
MIGRATION = "hardware.0014_audiopipeline_audio_gap_capture"
MANIFEST = "deploy/releases/r0194.json"
NOTES = "docs/releases/r0194.md"
GUIDES = {station: f"docs/releases/r0194_installation_{station.lower()}.md" for station in ("KOGR", "WRJE")}
RELEASE_FILES = {MANIFEST, NOTES, *GUIDES.values(), "updatecenter/tests/test_r0194_release.py"}
#: Every file outside documentation and tests that differs from r0193.
PRODUCT = {
    "M deploy/embed_recovery_bundles.sh",
    "M deploy/make_recovery_ready_archive.sh",
    "M encoders/services/encoder_manager.py",
    "M encoders/services/lkg.py",
    "M hardware/admin.py",
    "A hardware/migrations/0014_audiopipeline_audio_gap_capture.py",
    "M hardware/models.py",
    "M isadoraair/backup_assurance.py",
    "M isadoraair/web_release.py",
    "M library/management/commands/analyze_audio_gap.py",
    "A library/management/commands/collect_audio_gap.py",
    "A library/services/audio_gap_events.py",
    "A library/services/audio_gap_history.py",
    "M library/services/engine.py",
    "A monitoring/gap_capture_views.py",
    "A monitoring/services/gap_captures.py",
    "M monitoring/templates/monitoring/dashboard.html",
    "A monitoring/templates/monitoring/gap_header.html",
    "A monitoring/templates/monitoring/gap_history.html",
    "A monitoring/templates/monitoring/gap_script.html",
    "M monitoring/urls.py",
}
RESTARTS = ("isadoraair-gunicorn", "isadoraair-engine", "isadoraair-encoders")
# Migrations introduced by later releases. They are not part of r0194's contract and are not applied at its baseline.
LATER_MIGRATIONS = (("library", "0121_integrity_census"),)
LATER_REFS = tuple(f"{app}.{name}" for app, name in LATER_MIGRATIONS)


def release_identity():
    commits = git("log", "--full-history", "--no-renames", "--diff-filter=A", "--format=%H",
                  "HEAD", "--", MANIFEST).splitlines()
    assert len(commits) == 1, f"{MANIFEST} introduction commits: {commits!r}"
    return commits[0]


class R0194ReleaseContractTests(SimpleTestCase):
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

    def test_history_is_linear_from_r0193_through_the_reviewed_commits(self):
        self.assertEqual(git("rev-parse", f"{R0193}^{{tree}}"), R0193_TREE)
        self.assertEqual(git("rev-parse", f"{REVIEWED[0]}^{{tree}}"), ACCEPTED_TREE)
        line = [self.release, *REVIEWED, R0193]
        self.assertEqual(git("rev-list", "--parents", f"{R0193}..{self.release}").splitlines(),
                         [f"{commit} {parent}" for commit, parent in zip(line, line[1:])])      # no merges: GitHub rule on main

    def test_the_release_is_the_reviewed_product_and_five_files(self):
        self.assertEqual(changes(REVIEWED[0], self.release), {f"A {path}" for path in RELEASE_FILES})
        self.assertEqual(changes(R0193, self.release, ".", ":!docs", ":!*.md", ":(exclude,glob)**/tests/**", f":!{MANIFEST}"), PRODUCT)

    def test_chain_identifies_r0194_only_at_introduction(self):
        for chain in (self.chain, trusted_release.load_chain(repository(), self.release)):
            self.assertEqual([entry.manifest.release_id for entry in chain], [f"r{number:04d}" for number in range(1, 195)])
            self.assertEqual([(entry.manifest.release_id, entry.commit) for entry in chain[-2:]],
                             [("r0193", R0193), ("r0194", self.release)])
        self.assertEqual((installed_release_id(self.release), installed_release_id(R0193)), ("r0194", "r0193"))
        for commit in REVIEWED:
            self.assertIsNone(installed_release_id(commit), commit)
        self.assertEqual(changes(R0193, self.release, "deploy/releases", "deploy/migration_authorizations", "deploy/updater_attestations"),
                         {f"A {MANIFEST}"})

    def test_manifest_declares_three_restarts_and_one_additive_migration(self):
        manifest = application_manifest.validate_manifest_dict(self.manifest, source_label=MANIFEST)
        self.assertEqual((manifest.release_id, manifest.previous_release_id, manifest.minimum_updater_protocol_version),
                         ("r0194", "r0193", 5))
        self.assertEqual(self.manifest["minimum_supported_release_id"], "r0193")
        self.assertEqual((tuple(manifest.migrations_required), manifest.migration_compatibility), ((MIGRATION,), "additive"))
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
            manifest, self.release, ROOT, planner.app_label_paths_for_checkout(ROOT), R0193,
        )), [])

    def test_trusted_plan_restarts_web_engine_and_encoders_and_needs_no_manual_step(self):
        plans = [trusted_release.derive_plan(repo, self.release, R0193, "r0194", known_units=self.units) for repo in (self.repo, repository())]
        plan = plans[0]
        self.assertEqual(plan, plans[1])
        self.assertEqual((plan.installed_release_id, plan.installed_commit, plan.target_commit, plan.releases_in_plan),
                         ("r0193", R0193, self.release, ("r0194",)))
        self.assertEqual(plan.services_requiring_restart, RESTARTS)
        self.assertTrue(plan_restarts_engine(plan))
        self.assertEqual((tuple(plan.migrations_required), plan.migration_compatibility), ((MIGRATION,), "additive"))
        self.assertEqual(load_plan_authorizations(self.repo, self.release, plan), {})
        self.assertEqual(trusted_release.manual_blockers(plan, known_units=self.units), ())
        for field in (*base.EMPTY_FIELDS, *base.FALSE_FIELDS, "protected_runtime", "protected_runtime_transition"):
            self.assertFalse(getattr(plan, field), field)

    def test_an_older_station_is_told_to_install_r0193_first(self):
        with self.assertRaises(trusted_release.ReleaseError):
            trusted_release.derive_plan(self.repo, self.release, previous.R0192, "r0194", known_units=self.units)

    def test_protected_updater_units_static_and_dependencies_are_unchanged(self):
        """Generation 17 stays, so the recovery payload stays current."""
        for path in ("deploy/updater_runtime", "deploy/updater_attestations", "deploy/updater_bootstrap"):
            self.assertEqual(git("rev-parse", f"{self.release}:{path}"), git("rev-parse", f"{R0193}:{path}"), path)
        self.assertEqual(changes(R0193, self.release, "static", "deploy/*.service", "deploy/*.timer", "deploy/*.path", "deploy/*.conf",
                                 ":(glob)**/static/**", ":(glob)**/requirements*.txt"), set())
        self.assertEqual(changes(R0193, self.release, ":(glob)**/migrations/**"), {"A hardware/migrations/0014_audiopipeline_audio_gap_capture.py"})

    def test_services_that_are_not_restarted_did_not_change(self):
        self.assertEqual(changes(R0193, self.release, "active_messages", "aircheck", "rbds", "weather", "spoken", "production",
                                 "monitoring/services/probes.py", "monitoring/management", ":(exclude,glob)**/tests/**"), set())

    def test_the_encoder_script_no_longer_asks_the_source_for_its_time(self):
        old, new = (raw(commit, "encoders/services/encoder_manager.py").decode() for commit in (R0193, self.release))
        rendered = "'      source_time = source.time(),',"
        self.assertIn(rendered, old)
        self.assertNotIn(rendered, new)
        self.assertIn("without_frame_fetching_query(script)", new)          # and a saved one cannot bring it back
        for commit, version in ((R0193, 8), (self.release, 9)):
            self.assertIn(f"ENCODER_CONFIG_FORMAT_VERSION = {version}", raw(commit, "encoders/services/lkg.py").decode().splitlines())

    def test_automatic_captures_and_diagnostics_are_off_by_default(self):
        models = self.blob("hardware/models.py")
        for field in ("audio_gap_diagnostics_enabled", "audio_gap_auto_capture_enabled"):
            self.assertRegex(models, rf"{field} = models\.BooleanField\(\s*default=False")

    def test_release_documents_carry_the_contract(self):
        notes = " ".join(self.blob(NOTES).replace("**", "").split())
        for text in (R0193, "The program and every internet stream stop for some seconds", MIGRATION, "The recovery payload stays current",
                     "Nobody stops or starts them", "Until this release is installed, leave diagnostics off", "They are off and stay off",
                     "still have to be accepted at a station", "also happen with diagnostics off", "The streams are not watched from outside",
                     "Downloads need disk space for a moment", "at 10:42 and 10:51, remain unexplained", "does not claim to correct them",
                     "They come from the test environment", "Recovery is forward only"):
            self.assertIn(text, notes, text)
        for station, path in GUIDES.items():
            with self.subTest(station=station):
                text_of = self.blob(path)
                guide = " ".join(text_of.replace("**", "").replace("> ", "").split())
                for text in (R0193, f"This guide is for {station} only", "needs its own authorization", "Without all four, stop",
                             "The audio engine and the encoders restart", "so does every internet stream", "Leave audio-gap diagnostics off until step 8",
                             "Do not stop the analyzer or the backup timer", "No upload is in progress", "Without a successful backup, stop",
                             "the recovery payload is not refreshed", "do not override it", "last, directly before you start the job",
                             "clear the tick again at once", "Only Gunicorn, the engine and the encoders have a new `MainPID`", "back by themselves",
                             "Change nothing else on that page", "must print `probe 2`", "must say `tmpfs`", "HD stream, ten minutes at least",
                             "SD stream, ten minutes at least", "the reference", "while listening to a stream", "Automatic captures stay off",
                             "Record at least one hour", "the change of the hour", "Run Backup Now", "restart nothing", "keep the evidence",
                             "does not claim to correct them", "Never delete `analyzer.hold`", "Updates go forward only"):
                    self.assertIn(text, guide, text)
                self.assertIn({"KOGR": "Recommended here; it is your decision", "WRJE": "Optional here; it is your decision"}[station], guide)
                self.assertNotRegex(text_of, r"systemctl (stop|start|restart|mask|disable) isadoraair-(analyze|backup)")
                order = [text_of.index(text) for text in (
                    "## 1. Before", "tee ~/r0194-services-before.txt", "tee ~/r0194-units-before.txt", "Plan fingerprint", "tick **Enable audio-gap diagnostics**",
                    "## 2. Install", "## 3. Verify the update", "sha256sum /opt/isadoraair/deploy/releases/r0194.json", "showmigrations hardware",
                    "tee ~/r0194-services-after.txt", "tee ~/r0194-units-after.txt", "## 4. The audio-gap diagnostics", "## 5. Station acceptance",
                    "## 6. If an interruption or skipping is heard", "clear **Enable audio-gap diagnostics**", "systemctl restart isadoraair-encoders",
                    "## 7. If something does not work")]
                self.assertEqual(order, sorted(order))
                for block in re.findall(r"```bash\n(.*?)```", text_of, re.S):
                    subprocess.run(["bash", "-n"], input=block, text=True, check=True)
                (program,) = re.findall(r"<<'PY'\n(.*?)\nPY\n", text_of, re.S)
                compile(program, path, "exec")

    def test_what_the_guides_look_for_is_what_the_programs_use(self):
        for path, texts in {
            "library/services/engine.py": ("/run/isadoraair/post_stereotool_audio.json", "Trigger: pos=", "Prepared claimed"),
            "library/services/audio_gap_history.py": ("audio-gap-history",),
            "library/services/audio_gap_events.py": ("silence-events.jsonl", '"within_item"'),
            "encoders/services/encoder_manager.py": ("POST_STEREOTOOL_PROBE = 2", "encoders_"),
            "monitoring/services/gap_captures.py": ("no telemetry", "old instrumentation"),
            "library/management/commands/collect_audio_gap.py": ('"summary.txt"',),
            "monitoring/templates/monitoring/gap_header.html": ("Capture Audio Gap",),
            "monitoring/templates/monitoring/gap_history.html": ("Audio Gap Captures",),
            "hardware/models.py": ("Enable audio-gap diagnostics", "Capture confirmed interruptions automatically"),
            # Saving the tick alone does not restart the engine.
            "hardware/admin.py": ('_RESTART_PIPELINE_FIELDS = frozenset({"sample_rate", "program_gain_db"})',),
        }.items():
            for text in texts:
                self.assertIn(text, self.blob(path), path)


class R0194MigrationContractTests(TransactionTestCase):
    def test_protected_probe_classifies_applies_and_keeps_what_is_recorded(self):
        release = release_identity()
        repo = repository()
        units = trusted_release.resolve_known_managed_units(active_policy=active_policy())
        plan = trusted_release.derive_plan(repo, release, R0193, "r0194", known_units=units)
        executor = MigrationExecutor(connection)
        leaves = executor.loader.graph.leaf_nodes()
        node = tuple(MIGRATION.split(".", 1))
        baseline = sorted(set(leaves) - {node, *LATER_MIGRATIONS} | {("hardware", "0013_audiopipeline_supported_sample_rates")})
        try:
            executor.migrate(baseline)
            pipelines = executor.loader.project_state(baseline).apps.get_model("hardware", "AudioPipeline").objects
            pipelines.update_or_create(pk=1, defaults={"sample_rate": 44100, "audio_gap_diagnostics_enabled": True})
            before = list(pipelines.values())
            raw_probe = build_probe_payload(release_id="r0194", target_commit=release)
            probe = _strict_probe(json.dumps(raw_probe).encode(), review_context=True)
            self.assertEqual(probe["manifest_sha256"], hashlib.sha256((ROOT / MANIFEST).read_bytes()).hexdigest())
            # The probe describes the whole checkout, which may be newer than r0194.
            self.assertEqual(sorted(entry["ref"] for entry in probe["plan"]), sorted((MIGRATION, *LATER_REFS)))
            probe = dict(probe, plan=[entry for entry in probe["plan"] if entry["ref"] == MIGRATION],
                         nodes={ref: parents for ref, parents in probe["nodes"].items() if ref not in LATER_REFS},
                         manual_operations=[entry for entry in probe["manual_operations"] if entry["ref"] not in LATER_REFS])
            self.assertEqual([(entry["operation"], entry["classification"]) for entry in probe["plan"][0]["operations"]],
                             [("AddField", "additive")] * 4)
            self.assertEqual((probe["manual_operations"], probe["conflicts"]), ([], {}))
            current = {"nodes": {ref: parents for ref, parents in probe["nodes"].items() if ref != MIGRATION}}
            verifier = Executor.__new__(Executor)
            verifier.repository = repo
            verifier.approval_store = Mock()
            verifier.approval_store.find.return_value = None
            self.assertEqual(list(verifier._validate_target_schema(
                plan, probe, current, "r0194-fixture", migration_already_started=False, trusted_tip=release,
            )), [MIGRATION])
            self.assertEqual(verifier.last_authorization_source, "not_required")
            verifier.approval_store.find.assert_not_called()

            MigrationExecutor(connection).migrate(leaves)
            # Nothing recorded changed; the new settings have their defaults, automatic captures off.
            self.assertEqual(list(pipelines.values()), before)
            with connection.cursor() as cursor:
                cursor.execute("SELECT audio_gap_auto_capture_enabled, audio_gap_history_minutes, audio_gap_memory_limit_mb,"
                               " audio_gap_capture_storage_mb FROM hardware_audiopipeline")
                self.assertEqual(cursor.fetchall(), [(False, 20, 32, 500)])
            # A service still running r0193 goes on reading and saving its own fields.
            pipelines.filter(pk=1).update(audio_gap_diagnostics_enabled=False)
            final = build_probe_payload(release_id="r0194", target_commit=release)
            self.assertEqual((final["plan"], final["applied"]), ([], sorted(probe["applied"] + [MIGRATION, *LATER_REFS])))
        finally:
            MigrationExecutor(connection).migrate(leaves)
