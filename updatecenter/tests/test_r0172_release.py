"""Immutable r0172 release contract: durable background Track analysis (roadmap 2.29 R7), from r0171."""

import contextlib
import hashlib
import io
import json
import re
import subprocess
from unittest.mock import Mock

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import SimpleTestCase, TransactionTestCase
from django.utils import timezone

from . import test_r0171_release as previous
from .test_r0167_release import active_policy
from isadoraair_updater import release as trusted_release
from isadoraair_updater.executor import Executor, _strict_probe
from isadoraair_updater.migration_authorization import load_plan_authorizations

from library.services.engine_restart_safety import plan_restarts_engine
from monitoring.services.release_status import installed_release_id
from updatecenter import cross_check, manifest as application_manifest, planner
from updatecenter.management.commands.updatecenter_probe import build_probe_payload


ROOT, git, repository, base = previous.ROOT, previous.git, previous.repository, previous.base
# The r0171 release commit (published main, what both stations run).
R0171 = "24bee4a30381b5dd1b788fb9bb59748f512f9e88"
R0171_TREE = "eb30edc1082584c8316aabcee6543d10240251e7"
# The Gunicorn rule, the approved design, the reviewed candidate, and the accepted one.
RULE = "29df28830ec71f13b52b77c4c93de8e967b7c693"
DESIGN = "39c5ef20322ac04a865caa2c7eb62fad99ad6eb6"
REVIEWED = "3056644dc0baa031e15ff6f3ca67996972530fe8"
ENGINEERING = "d766be2f23457d1012e6437de1fd2fc4c5c2ad39"
ENGINEERING_TREE = "0a4860ec9334b04376e5ff4d17280eec09ff11cf"
# Accepted, plus one correction that the trusted planner made necessary.
CORRECTION = "dbb815d6142a0826a450e0640496983b069b4783"
CORRECTION_TREE = "0b4bcc1540e4cfc21d44381fcd05663b2280d028"
CORRECTION_CHANGES = {
    "M deploy/README.md", "M deploy/isadoraair-analyze.path", "M deploy/isadoraair-analyze.service",
    "A deploy/isadoraair-analyze.service.d/10-watcher.conf", "M deploy/restore/90-system-config.sh",
    "M docs/ANALYSIS_JOBS.md", "M docs/r7_durable_analysis/HANDOFF.md",
    "M library/tests/test_analysis_jobs_r7.py", "M library/tests/test_r0124_reanalyze.py",
}
# Earlier release contracts updated for the new migration and watcher, tests only: the release's parent.
CONTRACTS = "05e189460a6bd0cefd9f17a7bd5145c695435813"
CONTRACTS_TREE = "fb8e80de62b07a6b6003fa74278fb19e7fb596c0"
CONTRACTS_CHANGES = {f"M updatecenter/tests/test_{name}.py" for name in (
    "legacy_aircheck_retirement_units", "r0163_release", "r0164_release", "r0166_release")}
MANIFEST = "deploy/releases/r0172.json"
NOTES, RUNBOOK = "docs/releases/r0172.md", "docs/releases/r0172_installation.md"
RELEASE_FILES = {MANIFEST, NOTES, RUNBOOK, "updatecenter/tests/test_r0172_release.py"}
#: Every file outside documentation and tests that differs from r0171.
PRODUCT = {
    "A deploy/isadoraair-analyze.path", "A deploy/isadoraair-analyze.service.d/10-watcher.conf",
    "M deploy/restore/90-system-config.sh", "M isadoraair/test_runner.py",
    "M library/management/commands/analyze_tracks.py", "M library/management/commands/cd_rip_run.py",
    "M library/management/commands/fix_unknown_artists.py", "M library/management/commands/import_songs.py",
    "A library/migrations/0111_trackanalysisjob.py", "M library/models.py",
    "A library/services/analysis_jobs.py", "A library/services/analysis_worker.py",
    "M library/services/audio_identity.py", "M library/services/cue_markers.py", "M library/services/stereo_analysis.py",
    "M library/templates/library/categories.html", "M library/templates/library/track_detail.html",
    "M library/urls.py", "M library/views.py",
}
MIGRATION = "library.0111_trackanalysisjob"
RESTARTS = ("isadoraair-gunicorn",)
UNITS = ("isadoraair-analyze.path", "isadoraair-analyze.service", "isadoraair-analyze.timer")
TABLE = "library_trackanalysisjob"
# Migrations introduced by later releases. They are not part of r0172's contract and are not applied at its baseline.
LATER_MIGRATIONS = (("library", "0112_trackintegritycheck"), ("library", "0113_automatic_cue_out"), ("library", "0114_hour_refill_swap_and_arming"), ("library", "0115_analysis_config_graduation"), ("library", "0116_media_review"), ("library", "0117_media_remediation"), ("library", "0118_recurring_deliveries"),
                    ("library", "0119_upload_history"), ("library", "0120_track_split"),
                    ("library", "0121_integrity_census"), ("library", "0122_waveform_refresh"), ("library", "0123_registration_source"),
                    ("library", "0124_analysis_backend_retired"), ("library", "0125_deleted_track_file"),
                    ("library", "0126_rotation_policy_new_music"), ("library", "0127_default_weight_two"), ("library", "0128_logitem_new_music_selection"),
                    ("library", "0129_hybrid_promotion"))
LATER_REFS = tuple(f"{app}.{name}" for app, name in LATER_MIGRATIONS)


def release_identity():
    commits = git("log", "--full-history", "--no-renames", "--diff-filter=A", "--format=%H",
                  "HEAD", "--", MANIFEST).splitlines()
    assert len(commits) == 1, f"{MANIFEST} introduction commits: {commits!r}"
    return commits[0]


class R0172ReleaseContractTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.release = release_identity()
        cls.raw = git("show", f"{cls.release}:{MANIFEST}") + "\n"
        cls.manifest = json.loads(cls.raw)
        cls.repo = repository()
        cls.units = trusted_release.resolve_known_managed_units(active_policy=active_policy())
        cls.chain = trusted_release.load_chain(cls.repo, cls.release)

    def blob(self, path):
        return git("show", f"{self.release}:{path}")

    def test_history_is_linear_from_r0171_through_the_accepted_commits(self):
        self.assertEqual(git("rev-list", "-1", "--parents", self.release).split(), [self.release, CONTRACTS])
        for commit, tree in ((R0171, R0171_TREE), (ENGINEERING, ENGINEERING_TREE), (CORRECTION, CORRECTION_TREE),
                             (CONTRACTS, CONTRACTS_TREE)):
            self.assertEqual(git("rev-parse", f"{commit}^{{tree}}"), tree, commit)
        history = git("rev-list", f"{R0171}..{self.release}").splitlines()
        self.assertEqual((history[:5], history[-2:], len(history)),
                         ([self.release, CONTRACTS, CORRECTION, ENGINEERING, REVIEWED], [DESIGN, RULE], 12))
        self.assertEqual(git("rev-list", "--merges", f"{R0171}..{self.release}"), "")      # GitHub rule on main

    def test_the_release_is_the_accepted_product_its_one_correction_and_four_files(self):
        def changes(old, new):
            return {line.replace("\t", " ") for line in
                    git("diff", "--name-status", "--no-renames", old, new).splitlines()}
        self.assertEqual(changes(CONTRACTS, self.release), {f"A {path}" for path in RELEASE_FILES})
        self.assertEqual(changes(CORRECTION, CONTRACTS), CONTRACTS_CHANGES)          # tests only
        self.assertEqual(changes(ENGINEERING, CORRECTION), CORRECTION_CHANGES)      # no application code
        product = git("diff", "--name-status", "--no-renames", R0171, self.release, "--", ".", ":!docs", ":!*.md",
                      ":(exclude,glob)**/tests/**", f":!{MANIFEST}")
        self.assertEqual({line.replace("\t", " ") for line in product.splitlines()}, PRODUCT)

    def test_chain_identifies_r0172_only_at_introduction(self):
        self.assertEqual([entry.manifest.release_id for entry in self.chain],
                         [f"r{number:04d}" for number in range(1, 173)])
        self.assertEqual([(entry.manifest.release_id, entry.commit) for entry in self.chain[-2:]],
                         [("r0171", R0171), ("r0172", self.release)])
        self.assertEqual(installed_release_id(self.release), "r0172")
        self.assertEqual(installed_release_id(R0171), "r0171")
        for commit in (RULE, REVIEWED, ENGINEERING, CORRECTION, CONTRACTS):
            self.assertIsNone(installed_release_id(commit), commit)
        paths = ("deploy/releases", "deploy/migration_authorizations")
        before = git("ls-tree", "-r", R0171, "--", *paths).splitlines()
        after = git("ls-tree", "-r", self.release, "--", *paths).splitlines()
        self.assertEqual([line for line in after if line.partition("\t")[2] != MANIFEST], before)

    def test_manifest_declares_the_migration_and_gunicorn_only(self):
        manifest = application_manifest.validate_manifest_dict(self.manifest, source_label=MANIFEST)
        self.assertEqual((manifest.release_id, manifest.previous_release_id, manifest.minimum_updater_protocol_version),
                         ("r0172", "r0171", 5))
        self.assertEqual(self.manifest["minimum_supported_release_id"], "r0171")
        self.assertEqual((tuple(manifest.migrations_required), manifest.migration_compatibility),
                         ((MIGRATION,), "additive"))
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
            manifest, self.release, ROOT, planner.app_label_paths_for_checkout(ROOT), R0171,
        )), [])

    def test_trusted_plan_restarts_gunicorn_only_and_needs_no_manual_step(self):
        plan = trusted_release.derive_plan(self.repo, self.release, R0171, "r0172", known_units=self.units)
        self.assertEqual((plan.installed_release_id, plan.installed_commit, plan.target_commit, plan.releases_in_plan),
                         ("r0171", R0171, self.release, ("r0172",)))
        self.assertEqual(plan.services_requiring_restart, RESTARTS)
        self.assertFalse(plan_restarts_engine(plan))
        self.assertEqual((plan.migrations_required, plan.migration_compatibility), ((MIGRATION,), "additive"))
        self.assertEqual(load_plan_authorizations(self.repo, self.release, plan), {})
        self.assertEqual(trusted_release.manual_blockers(plan, known_units=self.units), ())
        for field in (*base.EMPTY_FIELDS, *base.FALSE_FIELDS, "protected_runtime", "protected_runtime_transition"):
            self.assertFalse(getattr(plan, field), field)

    def test_the_analyzer_units_are_not_the_updaters_and_the_timer_is_unchanged(self):
        for unit in UNITS:
            self.assertNotIn(unit, self.units)
            self.assertNotIn(unit, self.raw)
        # The planner refuses an undeclared template change, and blocks a declared unit that its policy does not name.
        self.assertEqual(git("diff", "--name-only", R0171, self.release, "--", ":(glob)deploy/*.service",
                             ":(glob)deploy/*.timer"), "")
        self.assertIn("ExecStartPre=-/usr/bin/rm -f /run/isadoraair/analysis.wake",
                      self.blob("deploy/isadoraair-analyze.service.d/10-watcher.conf"))
        self.assertIn("OnUnitActiveSec=1min", self.blob("deploy/isadoraair-analyze.timer"))
        self.assertIn("PathExists=/run/isadoraair/analysis.wake", self.blob("deploy/isadoraair-analyze.path"))

    def test_protected_runtime_stays_at_generation_16(self):
        descriptor = json.loads(self.blob("deploy/updater_runtime/protected-runtime-descriptor.json"))
        self.assertEqual((descriptor["generation"], descriptor["manifest_protocol_version"]), (16, 5))
        for path in ("deploy/updater_runtime", "deploy/updater_attestations", "deploy/updater_bootstrap"):
            self.assertEqual(git("rev-parse", f"{self.release}:{path}"), git("rev-parse", f"{R0171}:{path}"), path)

    def test_no_service_that_keeps_running_needs_the_new_modules(self):
        # The engine, recorder and message worker keep r0171's modules. The jobs are used only by Gunicorn, by
        # commands that start as their own process, and by cue_markers.request_analysis, whose r0171 version only sets
        # the column that the worker reads.
        users = git("grep", "-lE", r"import analysis_jobs|import analysis_worker|TrackAnalysisJob", self.release, "--", "*.py",
                    ":!docs", ":(exclude,glob)**/tests/**")
        self.assertEqual({line.removeprefix(f"{self.release}:") for line in users.splitlines()}, {
            "isadoraair/test_runner.py", "library/views.py", "library/models.py", "library/services/cue_markers.py",
            "library/services/analysis_jobs.py", "library/services/analysis_worker.py",
            "library/migrations/0111_trackanalysisjob.py",
            *(f"library/management/commands/{name}.py" for name in (
                "analyze_tracks", "cd_rip_run", "fix_unknown_artists", "import_songs"))})
        self.assertNotIn("db_constraint=True", self.blob("library/migrations/0111_trackanalysisjob.py"))
        self.assertIn("db_constraint=False", self.blob("library/migrations/0111_trackanalysisjob.py"))

    def test_global_analysis_default_is_unchanged(self):
        self.assertEqual(git("diff", "--name-only", R0171, self.release, "--", "isadoraair/settings.py",
                             "library/services/analysis_backend.py"), "")

    def test_release_documents_carry_the_contract(self):
        notes = " ".join(self.blob(NOTES).replace("**", "").split())
        raw = self.blob(RUNBOOK)
        runbook = " ".join(raw.replace("**", "").split())
        for text in (notes, runbook):
            for needle in (R0171, MIGRATION, "does not restart the audio engine", "WRJE", "15-minute"):
                self.assertIn(needle, text)
        for text in ("needs its own authorization", "Updates go forward only", "do not reverse the migration",
                     "finish with the timer started again", "Do not change the interval now", "no email or SMS",
                     "do not reanalyze the whole library", "No reboot is needed"):
            self.assertIn(text, runbook, text)
        order = [raw.index(text) for text in (
            "stop isadoraair-analyze.timer", "## 2. Install and verify", "## 3. Install the watcher",
            "10-watcher.conf /etc/systemd", "enable --now isadoraair-analyze.path",
            "start isadoraair-analyze.timer", "## 5. Production qualification", "## 6. Timer only")]
        self.assertEqual(order, sorted(order))
        for block in re.findall(r"```bash\n(.*?)```", raw, re.S):
            subprocess.run(["bash", "-n"], input=block, text=True, check=True)


class R0172MigrationContractTests(TransactionTestCase):
    def test_protected_probe_classifies_applies_and_leaves_the_library_as_it_was(self):
        release = release_identity()
        repo = repository()
        units = trusted_release.resolve_known_managed_units(active_policy=active_policy())
        plan = trusted_release.derive_plan(repo, release, R0171, "r0172", known_units=units)
        executor = MigrationExecutor(connection)
        leaves = executor.loader.graph.leaf_nodes()
        node = tuple(MIGRATION.split(".", 1))
        baseline = sorted(set(leaves) - {node, *LATER_MIGRATIONS} | {("library", "0110_category_analysis_backend")})
        try:
            executor.migrate(baseline)
            self.assertNotIn(TABLE, connection.introspection.table_names())
            apps = executor.loader.project_state(baseline).apps
            artist = apps.get_model("library", "Artist").objects.create(name="Example")
            asked = timezone.now()
            old = apps.get_model("library", "Track").objects.create(
                filepath="/srv/example/song.flac", filename="song.flac", title="Song", artist=artist,
                next_start_seconds=180.5, analysis_requested_at=asked)
            raw = build_probe_payload(release_id="r0172", target_commit=release)
            probe = _strict_probe(json.dumps(raw).encode(), review_context=True)
            self.assertEqual(probe["manifest_sha256"], hashlib.sha256((ROOT / MANIFEST).read_bytes()).hexdigest())
            # The probe describes the whole checkout, which may be newer than r0172 (as in r0166's test).
            self.assertEqual(sorted(entry["ref"] for entry in probe["plan"]), sorted((MIGRATION, *LATER_REFS)))
            probe = dict(probe, plan=[entry for entry in probe["plan"] if entry["ref"] == MIGRATION],
                         nodes={ref: parents for ref, parents in probe["nodes"].items() if ref not in LATER_REFS},
                         manual_operations=[entry for entry in probe["manual_operations"] if entry["ref"] not in LATER_REFS])
            operations = probe["plan"][0]["operations"]
            self.assertEqual({operation["operation"] for operation in operations} - {"AddIndex"}, {"CreateModel"})
            self.assertTrue(all(operation["classification"] == "additive" for operation in operations))
            self.assertEqual((probe["manual_operations"], probe["conflicts"]), ([], {}))
            current = {"nodes": {ref: parents for ref, parents in probe["nodes"].items() if ref != MIGRATION}}
            verifier = Executor.__new__(Executor)
            verifier.repository = repo
            verifier.approval_store = Mock()
            verifier.approval_store.find.return_value = None
            self.assertEqual(list(verifier._validate_target_schema(
                plan, probe, current, "r0172-fixture", migration_already_started=False, trusted_tip=release,
            )), [MIGRATION])
            self.assertEqual(verifier.last_authorization_source, "not_required")
            verifier.approval_store.find.assert_not_called()

            migrated = MigrationExecutor(connection).migrate(leaves).apps
            self.assertIn(TABLE, connection.introspection.table_names())
            with connection.cursor() as cursor:
                relations = connection.introspection.get_relations(cursor, TABLE)
            self.assertNotIn("track_id", relations)                 # an older process can still delete a Track
            job, track = migrated.get_model("library", "TrackAnalysisJob"), migrated.get_model("library", "Track")
            self.assertEqual(job.objects.count(), 0)
            kept = track.objects.get(pk=old.pk)
            self.assertEqual((kept.next_start_seconds, kept.analysis_requested_at), (180.5, asked))
            final = build_probe_payload(release_id="r0172", target_commit=release)
            self.assertEqual((final["plan"], final["applied"]), ([], sorted(probe["applied"] + [MIGRATION, *LATER_REFS])))
            # The guide's job list works on the migrated table.
            job.objects.create(track_id=old.pk, state="completed", origin="operator", requested_at=asked,
                               started_at=asked, finished_at=asked)
            code = re.search(r"-c '(from library.models import TrackAnalysisJob as J\n.*?)'\)",
                             (ROOT / RUNBOOK).read_text(), re.S)[1]
            with contextlib.redirect_stdout(io.StringIO()) as output:
                exec(code, {})
            self.assertIn(f"{old.pk} completed operator", output.getvalue())
        finally:
            MigrationExecutor(connection).migrate(leaves)
