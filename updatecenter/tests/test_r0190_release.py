"""Immutable r0190 release contract: Track Splitting and the Upload History date defaults, from r0189."""

import ast
import contextlib
import hashlib
import io
import json
import re
import subprocess
from unittest.mock import Mock

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import SimpleTestCase, TestCase, TransactionTestCase
from django.utils import timezone

from . import test_r0189_release as previous
from .test_r0167_release import active_policy
from isadoraair_updater import release as trusted_release
from isadoraair_updater.executor import Executor, _strict_probe
from isadoraair_updater.migration_authorization import load_plan_authorizations

from library.services.engine_restart_safety import plan_restarts_engine
from monitoring.services.release_status import installed_release_id
from updatecenter import cross_check, manifest as application_manifest, planner
from updatecenter.management.commands.updatecenter_probe import build_probe_payload


ROOT, git, repository, base = previous.ROOT, previous.git, previous.repository, previous.base
# The r0189 release commit (published main).
R0189 = "55638358111b6d80906ea1d93dc9ceb3ba0cceb6"
R0189_TREE = "270e7dae8580e201f65582d15e5056e121ba1957"
# The engineering commits, newest first. The first, the direct parent, is the accepted candidate.
REVIEWED = ("76b27b6b60b45639f16970573680cf870a934fb9",
            "ec9c4ee18b055666164300e453f31bd7a9aab717",
            "546a168780a8da696e949939e6f146d1d473eaeb",
            "cc7ee048f11596e3a2eb238cb761a0425e15e655",
            "d9ed0b8fd4276dbbe30ab6207780ec1117980853",
            "7855553e781a0e33ff1ac9932a0bcb41c56adea3",
            "efdca81e0b861ebb664342b384fa6db3a2b5fd09",
            "16e8d00b1acbf2d0ad505bb8e9fce87fe3d1e5a1")
ACCEPTED_TREE = "6982a3462704b77716e7c979a9bf2196daf174ef"
MIGRATION = "library.0120_track_split"
MANIFEST = "deploy/releases/r0190.json"
NOTES = "docs/releases/r0190.md"
GUIDES = {station: f"docs/releases/r0190_installation_{station.lower()}.md" for station in ("KOGR", "WRJE")}
RELEASE_FILES = {MANIFEST, NOTES, *GUIDES.values(), "updatecenter/tests/test_r0190_release.py"}
#: Every file outside documentation and tests that differs from r0189.
PRODUCT = {
    "A library/migrations/0120_track_split.py",
    "M library/models.py",
    "A library/services/flac_split.py",
    "M library/services/library_duplicate_resolution.py",
    "M library/services/media_publication.py",
    "M library/services/media_remediation.py",
    "A library/services/track_split.py",
    "M library/services/upload_report.py",
    "M library/templates/library/_media_review.html",
    "M library/templates/library/reports.html",
    "A library/templates/library/track_split.html",
    "M library/templates/library/upload_history.html",
    "M library/urls.py",
    "M library/views.py",
    "A library/views_split.py",
    "M library/views_uploads.py",
}
RESTARTS = ("isadoraair-gunicorn",)
# Migrations introduced by later releases. They are not part of r0190's contract and are not applied at its baseline.
LATER_MIGRATIONS = (("library", "0121_integrity_census"), ("library", "0122_waveform_refresh"), ("library", "0123_registration_source"),
                    ("library", "0124_analysis_backend_retired"), ("library", "0125_deleted_track_file"),
                    ("library", "0126_rotation_policy_new_music"), ("library", "0127_default_weight_two"), ("library", "0128_logitem_new_music_selection"),
                    ("library", "0129_hybrid_promotion"))
LATER_REFS = tuple(f"{app}.{name}" for app, name in LATER_MIGRATIONS)


def release_identity():
    commits = git("log", "--full-history", "--no-renames", "--diff-filter=A", "--format=%H",
                  "HEAD", "--", MANIFEST).splitlines()
    assert len(commits) == 1, f"{MANIFEST} introduction commits: {commits!r}"
    return commits[0]


def known_units():
    return trusted_release.resolve_known_managed_units(active_policy=active_policy())


def functions(source):
    return {node.name: ast.dump(node) for node in ast.parse(source).body
            if isinstance(node, (ast.FunctionDef, ast.ClassDef))}


class R0190ReleaseContractTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.release = release_identity()
        cls.raw = git("show", f"{cls.release}:{MANIFEST}") + "\n"
        cls.manifest = json.loads(cls.raw)
        cls.repo = repository()
        cls.units = known_units()
        cls.chain = trusted_release.load_chain(cls.repo, cls.release)

    def blob(self, path):
        return git("show", f"{self.release}:{path}")

    def test_history_is_linear_from_r0189_through_the_accepted_commits(self):
        self.assertEqual(git("rev-parse", f"{R0189}^{{tree}}"), R0189_TREE)
        self.assertEqual(git("rev-parse", f"{REVIEWED[0]}^{{tree}}"), ACCEPTED_TREE)
        line = [self.release, *REVIEWED, R0189]
        self.assertEqual(git("rev-list", "--parents", f"{R0189}..{self.release}").splitlines(),
                         [f"{commit} {parent}" for commit, parent in zip(line, line[1:])])      # no merges: GitHub rule on main

    def test_the_release_is_the_accepted_product_and_five_files(self):
        def changes(old, new, *paths):
            return {line.replace("\t", " ") for line in
                    git("diff", "--name-status", "--no-renames", old, new, "--", *paths).splitlines()}
        self.assertEqual(changes(REVIEWED[0], self.release), {f"A {path}" for path in RELEASE_FILES})
        self.assertEqual(changes(R0189, self.release, ".", ":!docs", ":!*.md", ":(exclude,glob)**/tests/**",
                                 f":!{MANIFEST}"), PRODUCT)

    def test_chain_identifies_r0190_only_at_introduction(self):
        self.assertEqual([entry.manifest.release_id for entry in self.chain],
                         [f"r{number:04d}" for number in range(1, 191)])
        self.assertEqual([(entry.manifest.release_id, entry.commit) for entry in self.chain[-2:]],
                         [("r0189", R0189), ("r0190", self.release)])
        self.assertEqual(installed_release_id(self.release), "r0190")
        self.assertEqual(installed_release_id(R0189), "r0189")
        for commit in REVIEWED:
            self.assertIsNone(installed_release_id(commit), commit)
        paths = ("deploy/releases", "deploy/migration_authorizations")
        before = git("ls-tree", "-r", R0189, "--", *paths).splitlines()
        after = git("ls-tree", "-r", self.release, "--", *paths).splitlines()
        self.assertEqual([line for line in after if line.partition("\t")[2] != MANIFEST], before)

    def test_manifest_declares_the_migration_and_one_restart(self):
        manifest = application_manifest.validate_manifest_dict(self.manifest, source_label=MANIFEST)
        self.assertEqual((manifest.release_id, manifest.previous_release_id, manifest.minimum_updater_protocol_version),
                         ("r0190", "r0189", 5))
        self.assertEqual(self.manifest["minimum_supported_release_id"], "r0189")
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
            manifest, self.release, ROOT, planner.app_label_paths_for_checkout(ROOT), R0189,
        )), [])

    def test_trusted_plan_restarts_gunicorn_only_and_needs_no_manual_step(self):
        plan = trusted_release.derive_plan(self.repo, self.release, R0189, "r0190", known_units=self.units)
        self.assertEqual((plan.installed_release_id, plan.installed_commit, plan.target_commit, plan.releases_in_plan),
                         ("r0189", R0189, self.release, ("r0190",)))
        self.assertEqual(plan.services_requiring_restart, RESTARTS)
        self.assertFalse(plan_restarts_engine(plan))
        self.assertEqual((plan.migrations_required, plan.migration_compatibility), ((MIGRATION,), "additive"))
        self.assertEqual(load_plan_authorizations(self.repo, self.release, plan), {})     # none needed
        self.assertEqual(trusted_release.manual_blockers(plan, known_units=self.units), ())
        for field in (*base.EMPTY_FIELDS, *base.FALSE_FIELDS, "protected_runtime", "protected_runtime_transition"):
            self.assertFalse(getattr(plan, field), field)

    def test_no_unit_static_or_dependency_changes(self):
        self.assertEqual(git("diff", "--name-only", R0189, self.release, "--", "deploy", f":!{MANIFEST}", "static",
                             ":(glob)**/static/**", ":(glob)**/requirements*.txt"), "")

    def test_protected_runtime_stays_at_generation_16(self):
        descriptor = json.loads(self.blob("deploy/updater_runtime/protected-runtime-descriptor.json"))
        self.assertEqual((descriptor["generation"], descriptor["manifest_protocol_version"]), (16, 5))
        for path in ("deploy/updater_runtime", "deploy/updater_attestations", "deploy/updater_bootstrap"):
            self.assertEqual(git("rev-parse", f"{self.release}:{path}"), git("rev-parse", f"{R0189}:{path}"), path)

    def test_the_services_that_go_on_did_not_change(self):
        """The engine and the other services keep running; only the web application and the analyzer have new work."""
        self.assertEqual(git("diff", "--name-only", R0189, self.release, "--", "active_messages", "aircheck", "monitoring",
                             "rbds", "encoders", "isadoraair", "weather", "spoken", "production", "library/services/engine.py",
                             "library/management/commands/run_engine.py", ":(exclude,glob)**/tests/**"), "")

    def test_what_the_running_engine_holds_of_the_publication_module_changed_only_in_publishing(self):
        path = "library/services/media_publication.py"
        old, new = functions(git("show", f"{R0189}:{path}")), functions(self.blob(path))
        self.assertEqual(sorted(name for name in old.keys() | new.keys() if old.get(name) != new.get(name)), ["publish"])

    def test_the_migration_only_adds_a_column_and_choices(self):
        migration = self.blob("library/migrations/0120_track_split.py")
        self.assertNotRegex(migration, r"RunPython|RunSQL|AlterModel|RemoveField|RemoveIndex|CreateModel|DeleteModel|Rename")
        self.assertEqual(re.findall(r"migrations\.(\w+)\(", migration), ["AddField", "AlterField", "AlterField"])
        self.assertIn("field=models.CharField(blank=True, max_length=4, null=True)", migration)

    def test_release_documents_carry_the_contract(self):
        notes = " ".join(self.blob(NOTES).replace("**", "").split())
        for text in (R0189, MIGRATION, "no migration authorization is needed", "The audio engine is not restarted",
                     "FLAC only", "16 or 24 bit, mono or stereo", "Two parts", "No fades, no normalization, no lossy transcoding",
                     "only approximately", "A very large recording on a slow disk can time out", "at the analyzer's next run",
                     "is not an undo of the split", "Firefox, real phones, WRJE's disk performance", "68 VoiceTrack tests",
                     "Recovery is forward only"):
            self.assertIn(text, notes, text)
        for station, path in GUIDES.items():
            with self.subTest(station=station):
                raw = self.blob(path)
                guide = " ".join(raw.replace("**", "").split())
                for text in (R0189, MIGRATION, f"This guide is for {station} only", "needs its own authorization",
                             "Without all four, stop", "No upload is in progress", "Updates go forward only",
                             "finish with part 3", "Do not start the Update Center job until this prints `inactive`",
                             "[X] 0120_track_split", "Only Gunicorn has a new",
                             "The engine's `MainPID` and `InvocationID` are unchanged",
                             "one FLAC Track that the station can do without", "Split only this one",
                             "the chosen Track still has its old title and length", "same sample rate, bits and channels",
                             "waveform verified: True", "Kept originals", "one split session with two entries",
                             "the chosen Track is not in it", "no second split, no second session", "It is not an undo",
                             "slow disk", "Do not check out r0189 by hand", "do not reverse the migration"):
                    self.assertIn(text, guide, text)
                order = [raw.index(text) for text in (
                    "No upload is in progress", "tee ~/r0190-services-before.txt",
                    "stop isadoraair-analyze.path isadoraair-analyze.timer", "is-active isadoraair-analyze.service",
                    "## 2. Install and verify", "sha256sum /opt/isadoraair/deploy/releases/r0190.json", "showmigrations library",
                    "tee ~/r0190-services-after.txt", "start isadoraair-analyze.path isadoraair-analyze.timer",
                    "systemctl --failed", "## 4. Station acceptance", "## 5. If something does not work")]
                self.assertEqual(order, sorted(order))
                self.assertNotRegex(raw, r"systemctl (stop|restart) isadoraair-engine|stop isadoraair-analyze\.service")
        for path in GUIDES.values():
            for block in re.findall(r"```bash\n(.*?)```", self.blob(path), re.S):
                subprocess.run(["bash", "-n"], input=block, text=True, check=True)


class R0190GuideCommandTests(TestCase):
    def test_the_read_only_programs_of_the_guides_run(self):
        """They use the new column and feature and cannot all run at a station before the update."""
        for path in GUIDES.values():
            programs = re.findall(r"manage\.py shell -v 0 -c '([^']*)'", git("show", f"{release_identity()}:{path}"))
            self.assertEqual(len(programs), 4, path)
            said = io.StringIO()
            for program in programs:
                with contextlib.redirect_stdout(said):
                    exec(compile(program, path, "exec"), {})
            for text in ("CD rips open: 0 | Tracks added in the last 10 minutes: 0 | repairs or replacements open: 0",
                         "tracks: 0 ready: 0 held: []", "categories analyzed with D4-P: [",
                         "completed splits: 0 | split sessions in Upload History: 0"):
                self.assertIn(text, said.getvalue())


class R0190MigrationContractTests(TransactionTestCase):
    def test_protected_probe_classifies_applies_and_keeps_what_is_recorded(self):
        release = release_identity()
        repo = repository()
        units = known_units()
        plan = trusted_release.derive_plan(repo, release, R0189, "r0190", known_units=units)
        executor = MigrationExecutor(connection)
        leaves = executor.loader.graph.leaf_nodes()
        node = tuple(MIGRATION.split(".", 1))
        baseline = sorted(set(leaves) - {node, *LATER_MIGRATIONS} | {("library", "0119_upload_history")})
        try:
            executor.migrate(baseline)
            apps = executor.loader.project_state(baseline).apps
            kind, _ = apps.get_model("library", "CategoryKind").objects.get_or_create(code="music", defaults={"name": "Music"})
            category = apps.get_model("library", "Category").objects.create(code="Example", name="Example", kind=kind)
            artist = apps.get_model("library", "Artist").objects.create(name="Example")
            names = ("Track", "TrackAnalysisJob", "UploadSession", "UploadItem", "MediaRemediation")
            tracks, jobs, sessions, items, remediations = [apps.get_model("library", name).objects for name in names]
            now = timezone.now()
            track = tracks.create(title="1", artist=artist, category=category, filepath="/nonexistent/1.flac", ready2air=True)
            jobs.create(track=track, state="failed", origin="operator", requested_at=now, error_code="undecodable")
            session = sessions.create(source="browser", created_at=now, last_activity_at=now)
            items.create(session=session, position=0, created_at=now, original_filename="1.flac", result="imported")
            remediations.create(track_id=track.pk, track_label="1", created_at=now, kind="repair", folder="f",
                                original_path="/nonexistent/1.flac", state="completed")

            def recorded():
                return [list(model.order_by("pk").values()) for model in (tracks, jobs, sessions, items, remediations)]
            before = recorded()
            raw = build_probe_payload(release_id="r0190", target_commit=release)
            probe = _strict_probe(json.dumps(raw).encode(), review_context=True)
            self.assertEqual(probe["manifest_sha256"], hashlib.sha256((ROOT / MANIFEST).read_bytes()).hexdigest())
            # The probe describes the whole checkout, which may be newer than r0190.
            self.assertEqual(sorted(entry["ref"] for entry in probe["plan"]), sorted((MIGRATION, *LATER_REFS)))
            probe = dict(probe, plan=[entry for entry in probe["plan"] if entry["ref"] == MIGRATION],
                         nodes={ref: parents for ref, parents in probe["nodes"].items() if ref not in LATER_REFS},
                         manual_operations=[entry for entry in probe["manual_operations"] if entry["ref"] not in LATER_REFS])
            operations = probe["plan"][0]["operations"]
            self.assertEqual([(entry["operation"], entry["classification"]) for entry in operations],
                             [("AddField", "additive"), *[("AlterField", "additive")] * 2])
            self.assertEqual((probe["manual_operations"], probe["conflicts"]), ([], {}))
            current = {"nodes": {ref: parents for ref, parents in probe["nodes"].items() if ref != MIGRATION}}
            verifier = Executor.__new__(Executor)
            verifier.repository = repo
            verifier.approval_store = Mock()
            verifier.approval_store.find.return_value = None
            self.assertEqual(list(verifier._validate_target_schema(
                plan, probe, current, "r0190-fixture", migration_already_started=False, trusted_tip=release,
            )), [MIGRATION])
            self.assertEqual(verifier.last_authorization_source, "not_required")
            verifier.approval_store.find.assert_not_called()

            MigrationExecutor(connection).migrate(leaves)
            # Nothing recorded changed, and the new column is empty.
            self.assertEqual(recorded(), before)
            with connection.cursor() as cursor:
                cursor.execute("SELECT count(*), count(split_role) FROM library_uploaditem")
                self.assertEqual(cursor.fetchone(), (1, 0))
            # A service still running r0189 goes on: its own models, without the column, still write and delete.
            items.create(session=session, position=1, created_at=now, original_filename="2.flac")
            remediations.create(track_id=track.pk, track_label="1", created_at=now, kind="replace", folder="g",
                                original_path="/nonexistent/1.flac", state="cancelled")
            session.delete()
            final = build_probe_payload(release_id="r0190", target_commit=release)
            self.assertEqual((final["plan"], final["applied"]), ([], sorted(probe["applied"] + [MIGRATION, *LATER_REFS])))
        finally:
            MigrationExecutor(connection).migrate(leaves)
