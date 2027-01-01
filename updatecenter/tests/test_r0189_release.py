"""Immutable r0189 release contract: Media Upload History and import qualification, from r0188."""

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

from . import test_r0188_release as previous
from .test_r0167_release import active_policy
from isadoraair_updater import release as trusted_release
from isadoraair_updater.executor import Executor, _strict_probe
from isadoraair_updater.migration_authorization import load_plan_authorizations

from library.services.engine_restart_safety import plan_restarts_engine
from monitoring.services.release_status import installed_release_id
from updatecenter import cross_check, manifest as application_manifest, planner
from updatecenter.management.commands.updatecenter_probe import build_probe_payload


ROOT, git, repository, base = previous.ROOT, previous.git, previous.repository, previous.base
# The r0188 release commit (published main).
R0188 = "bd919384bc43e353d199729983b5768871aeb9c2"
R0188_TREE = "fdbead5b4201ec0f4e591a911d38492b44016ab1"
# The engineering commits, newest first. The first, the direct parent, is the accepted candidate.
REVIEWED = ("7ed16a1d97c54193f8f28d951fbe0567865461a5",
            "b5881775a6f59d8667d37c9a3879dbb4c505a4d5",
            "12c44c8e954ef3f2875641b4eea5cad84814bf8f",
            "28e8e0d1022ed18806595f6d3d68471226fc4f65",
            "92f856b0a25551df7dd91071cd9bb8d767bf85f3",
            "193a27b5c234d0401b6960faa04ca4708f366613",
            "2edf8bbdff8516c3169273cb7891b39c07a2d83b",
            "49ad7d7b0d167ef9112a246e7c02ff7af3cdd822",
            "97f9fc03c95bdf7120f31950953744fcafed3a51",
            "e7294f74315615abfa1f186af95842f7d6eafb2a",
            "2a088ad79bb37e721f89b0101632162a8d3a9ecf",
            "fa7a6839ef50129d749468ce474946c7ef0cf49d")
ACCEPTED_TREE = "eefbdcd814ee600cce22d787b724965916d1ef26"
MIGRATION = "library.0119_upload_history"
MANIFEST = "deploy/releases/r0189.json"
NOTES = "docs/releases/r0189.md"
GUIDES = {station: f"docs/releases/r0189_installation_{station.lower()}.md" for station in ("KOGR", "WRJE")}
RELEASE_FILES = {MANIFEST, NOTES, *GUIDES.values(), "updatecenter/tests/test_r0189_release.py"}
#: Every file outside documentation and tests that differs from r0188.
PRODUCT = {
    "M library/admin.py",
    "M library/management/commands/cd_rip_run.py",
    "M library/management/commands/import_songs.py",
    "A library/migrations/0119_upload_history.py",
    "M library/models.py",
    "M library/services/analysis_worker.py",
    "A library/services/bulk_remediation.py",
    "A library/services/guarded_deletion.py",
    "M library/services/hidden_track_detection.py",
    "M library/services/integrity_checks.py",
    "M library/services/library_duplicate_resolution.py",
    "M library/services/media_review.py",
    "A library/services/upload_history.py",
    "A library/services/upload_report.py",
    "M library/services/waveform_cache.py",
    "A library/templates/library/_bulk_remediation.html",
    "M library/templates/library/_media_review.html",
    "M library/templates/library/import.html",
    "M library/templates/library/library.html",
    "M library/templates/library/reconciliation.html",
    "M library/templates/library/reports.html",
    "M library/templates/library/track_detail.html",
    "A library/templates/library/upload_history.html",
    "M library/urls.py",
    "M library/views.py",
    "A library/views_uploads.py",
}
RESTARTS = ("isadoraair-gunicorn",)
# Migrations introduced by later releases. They are not part of r0189's contract and are not applied at its baseline.
LATER_MIGRATIONS = (("library", "0120_track_split"),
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


def known_units():
    return trusted_release.resolve_known_managed_units(active_policy=active_policy())


class R0189ReleaseContractTests(SimpleTestCase):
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

    def test_history_is_linear_from_r0188_through_the_accepted_commits(self):
        self.assertEqual(git("rev-parse", f"{R0188}^{{tree}}"), R0188_TREE)
        self.assertEqual(git("rev-parse", f"{REVIEWED[0]}^{{tree}}"), ACCEPTED_TREE)
        line = [self.release, *REVIEWED, R0188]
        self.assertEqual(git("rev-list", "--parents", f"{R0188}..{self.release}").splitlines(),
                         [f"{commit} {parent}" for commit, parent in zip(line, line[1:])])      # no merges: GitHub rule on main

    def test_the_release_is_the_accepted_product_and_five_files(self):
        def changes(old, new, *paths):
            return {line.replace("\t", " ") for line in
                    git("diff", "--name-status", "--no-renames", old, new, "--", *paths).splitlines()}
        self.assertEqual(changes(REVIEWED[0], self.release), {f"A {path}" for path in RELEASE_FILES})
        self.assertEqual(changes(R0188, self.release, ".", ":!docs", ":!*.md", ":(exclude,glob)**/tests/**",
                                 f":!{MANIFEST}"), PRODUCT)

    def test_chain_identifies_r0189_only_at_introduction(self):
        self.assertEqual([entry.manifest.release_id for entry in self.chain],
                         [f"r{number:04d}" for number in range(1, 190)])
        self.assertEqual([(entry.manifest.release_id, entry.commit) for entry in self.chain[-2:]],
                         [("r0188", R0188), ("r0189", self.release)])
        self.assertEqual(installed_release_id(self.release), "r0189")
        self.assertEqual(installed_release_id(R0188), "r0188")
        for commit in REVIEWED:
            self.assertIsNone(installed_release_id(commit), commit)
        paths = ("deploy/releases", "deploy/migration_authorizations")
        before = git("ls-tree", "-r", R0188, "--", *paths).splitlines()
        after = git("ls-tree", "-r", self.release, "--", *paths).splitlines()
        self.assertEqual([line for line in after if line.partition("\t")[2] != MANIFEST], before)

    def test_manifest_declares_the_migration_and_one_restart(self):
        manifest = application_manifest.validate_manifest_dict(self.manifest, source_label=MANIFEST)
        self.assertEqual((manifest.release_id, manifest.previous_release_id, manifest.minimum_updater_protocol_version),
                         ("r0189", "r0188", 5))
        self.assertEqual(self.manifest["minimum_supported_release_id"], "r0188")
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
            manifest, self.release, ROOT, planner.app_label_paths_for_checkout(ROOT), R0188,
        )), [])

    def test_trusted_plan_restarts_gunicorn_only_and_needs_no_manual_step(self):
        plan = trusted_release.derive_plan(self.repo, self.release, R0188, "r0189", known_units=self.units)
        self.assertEqual((plan.installed_release_id, plan.installed_commit, plan.target_commit, plan.releases_in_plan),
                         ("r0188", R0188, self.release, ("r0189",)))
        self.assertEqual(plan.services_requiring_restart, RESTARTS)
        self.assertFalse(plan_restarts_engine(plan))
        self.assertEqual((plan.migrations_required, plan.migration_compatibility), ((MIGRATION,), "additive"))
        self.assertEqual(load_plan_authorizations(self.repo, self.release, plan), {})     # none needed
        self.assertEqual(trusted_release.manual_blockers(plan, known_units=self.units), ())
        for field in (*base.EMPTY_FIELDS, *base.FALSE_FIELDS, "protected_runtime", "protected_runtime_transition"):
            self.assertFalse(getattr(plan, field), field)

    def test_no_unit_static_or_dependency_changes(self):
        self.assertEqual(git("diff", "--name-only", R0188, self.release, "--", "deploy", f":!{MANIFEST}", "static",
                             ":(glob)**/static/**", ":(glob)**/requirements*.txt"), "")

    def test_protected_runtime_stays_at_generation_16(self):
        descriptor = json.loads(self.blob("deploy/updater_runtime/protected-runtime-descriptor.json"))
        self.assertEqual((descriptor["generation"], descriptor["manifest_protocol_version"]), (16, 5))
        for path in ("deploy/updater_runtime", "deploy/updater_attestations", "deploy/updater_bootstrap"):
            self.assertEqual(git("rev-parse", f"{self.release}:{path}"), git("rev-parse", f"{R0188}:{path}"), path)

    def test_the_services_that_go_on_did_not_change(self):
        """The engine and the other services keep running; only the web application and the analyzer have new work."""
        self.assertEqual(git("diff", "--name-only", R0188, self.release, "--", "active_messages", "aircheck", "monitoring",
                             "rbds", "encoders", "isadoraair", "weather", "spoken", "production", "library/services/engine.py",
                             "library/management/commands/run_engine.py", ":(exclude,glob)**/tests/**"), "")

    def test_the_migration_only_adds(self):
        migration = self.blob("library/migrations/0119_upload_history.py")
        self.assertNotRegex(migration, r"RunPython|RunSQL|AlterField|AlterModel|RemoveField|RemoveIndex|DeleteModel|Rename")

    def test_release_documents_carry_the_contract(self):
        notes = " ".join(self.blob(NOTES).replace("**", "").split())
        for text in (R0188, MIGRATION, "no migration authorization is needed", "The audio engine is not restarted",
                     "are not added to the upload history", "only when the analyzer runs", "Matched at import",
                     "nothing is deleted", "Django Admin and the maintenance commands", "WRJE's disk was not measured",
                     "Firefox was not tested", "cannot establish that a recording is complete", "Track Splitting"):
            self.assertIn(text, notes, text)
        for station, path in GUIDES.items():
            with self.subTest(station=station):
                raw = self.blob(path)
                guide = " ".join(raw.replace("**", "").split())
                for text in (R0188, MIGRATION, f"This guide is for {station} only", "needs its own authorization",
                             "Without all four, stop", "No upload is in progress", "Updates go forward only",
                             "finish with part 3", "Do not start the Update Center job until this prints `inactive`",
                             "[X] 0119_upload_history", "Only Gunicorn has a new", "The engine's `MainPID` and `InvocationID` are unchanged",
                             "detect hidden tracks in new imports: True", "Upload nothing only for this", "no deliberately damaged file",
                             "one session for that selection", "its Tracks are still in the Library", "at least 101 files",
                             "Do not check out r0188 by hand", "do not reverse the migration"):
                    self.assertIn(text, guide, text)
                order = [raw.index(text) for text in (
                    "No upload is in progress", "stop isadoraair-analyze.path isadoraair-analyze.timer",
                    "is-active isadoraair-analyze.service", "## 2. Install and verify", "showmigrations library",
                    "start isadoraair-analyze.path isadoraair-analyze.timer", "## 4. Station acceptance", "Recovery")]
                self.assertEqual(order, sorted(order))
                self.assertNotRegex(raw, r"systemctl (stop|restart) isadoraair-engine|stop isadoraair-analyze\.service")
        wrje = " ".join(self.blob(GUIDES["WRJE"]).replace("**", "").split())
        for text in ("This part only looks. It ends with Cancel.", "Click Cancel.", "Deleting is not part of this installation"):
            self.assertIn(text, wrje, text)
        self.assertNotIn("preview a bulk delete", self.blob(GUIDES["KOGR"]))
        for path in GUIDES.values():
            for block in re.findall(r"```bash\n(.*?)```", self.blob(path), re.S):
                subprocess.run(["bash", "-n"], input=block, text=True, check=True)


class R0189GuideCommandTests(TestCase):
    def test_the_read_only_programs_of_the_guides_run(self):
        """They use the new tables and cannot run at a station before the update."""
        for path in GUIDES.values():
            programs = re.findall(r"manage\.py shell -v 0 -c '([^']*)'", git("show", f"{release_identity()}:{path}"))
            self.assertEqual(len(programs), 3, path)
            said = io.StringIO()
            for program in programs:
                with contextlib.redirect_stdout(said):
                    exec(compile(program, path, "exec"), {})
            for text in ("CD rips open: 0 | Tracks added in the last 10 minutes: 0", "tracks: 0 ready: 0 held: []",
                         "detect hidden tracks in new imports: None"):
                self.assertIn(text, said.getvalue())


class R0189MigrationContractTests(TransactionTestCase):
    def test_protected_probe_classifies_applies_and_keeps_tracks_and_jobs(self):
        release = release_identity()
        repo = repository()
        units = known_units()
        plan = trusted_release.derive_plan(repo, release, R0188, "r0189", known_units=units)
        executor = MigrationExecutor(connection)
        leaves = executor.loader.graph.leaf_nodes()
        node = tuple(MIGRATION.split(".", 1))
        baseline = sorted(set(leaves) - {node, *LATER_MIGRATIONS} | {("library", "0118_recurring_deliveries")})
        try:
            executor.migrate(baseline)
            apps = executor.loader.project_state(baseline).apps
            kind, _ = apps.get_model("library", "CategoryKind").objects.get_or_create(code="music", defaults={"name": "Music"})
            category = apps.get_model("library", "Category").objects.create(code="Example", name="Example", kind=kind)
            artist = apps.get_model("library", "Artist").objects.create(name="Example")
            tracks, jobs = apps.get_model("library", "Track").objects, apps.get_model("library", "TrackAnalysisJob").objects
            rows = [tracks.create(title=str(n), artist=artist, category=category, filepath=f"/nonexistent/{n}.flac", ready2air=n != 1)
                    for n in range(3)]
            jobs.create(track=rows[0], state="failed", origin="operator", requested_at=timezone.now(), error_code="undecodable")
            apps.get_model("library", "UploadConfig").objects.create(pk=1, max_batch_size_mb=1000)
            before = list(tracks.order_by("pk").values()), list(jobs.order_by("pk").values())
            raw = build_probe_payload(release_id="r0189", target_commit=release)
            probe = _strict_probe(json.dumps(raw).encode(), review_context=True)
            self.assertEqual(probe["manifest_sha256"], hashlib.sha256((ROOT / MANIFEST).read_bytes()).hexdigest())
            # The probe describes the whole checkout, which may be newer than r0189.
            self.assertEqual(sorted(entry["ref"] for entry in probe["plan"]), sorted((MIGRATION, *LATER_REFS)))
            probe = dict(probe, plan=[entry for entry in probe["plan"] if entry["ref"] == MIGRATION],
                         nodes={ref: parents for ref, parents in probe["nodes"].items() if ref not in LATER_REFS},
                         manual_operations=[entry for entry in probe["manual_operations"] if entry["ref"] not in LATER_REFS])
            operations = probe["plan"][0]["operations"]
            self.assertEqual([(entry["operation"], entry["classification"]) for entry in operations],
                             [("AddField", "additive"), *[("CreateModel", "additive")] * 2])
            self.assertEqual((probe["manual_operations"], probe["conflicts"]), ([], {}))
            current = {"nodes": {ref: parents for ref, parents in probe["nodes"].items() if ref != MIGRATION}}
            verifier = Executor.__new__(Executor)
            verifier.repository = repo
            verifier.approval_store = Mock()
            verifier.approval_store.find.return_value = None
            self.assertEqual(list(verifier._validate_target_schema(
                plan, probe, current, "r0189-fixture", migration_already_started=False, trusted_tip=release,
            )), [MIGRATION])
            self.assertEqual(verifier.last_authorization_source, "not_required")
            verifier.approval_store.find.assert_not_called()

            MigrationExecutor(connection).migrate(leaves)
            # No Track and no job changed, the history starts empty and the new setting is on.
            self.assertEqual((list(tracks.order_by("pk").values()), list(jobs.order_by("pk").values())), before)
            with connection.cursor() as cursor:
                cursor.execute("SELECT count(*) FROM library_uploadsession UNION ALL SELECT count(*) FROM library_uploaditem")
                self.assertEqual(cursor.fetchall(), [(0,), (0,)])
                cursor.execute("SELECT max_batch_size_mb, hidden_track_detection FROM library_uploadconfig")
                self.assertEqual(cursor.fetchall(), [(1000, True)])
            # A service still running r0188 goes on: its own models write and delete Tracks and save the configuration.
            self.assertEqual(tracks.filter(pk=rows[1].pk).update(ready2air=True), 1)
            tracks.filter(pk=rows[2].pk).delete()
            tracks.create(title="Later", artist=artist, category=category, filepath="/nonexistent/later.flac", ready2air=True)
            config = apps.get_model("library", "UploadConfig").objects.get(pk=1)
            config.max_batch_size_mb = 900
            config.save()
            final = build_probe_payload(release_id="r0189", target_commit=release)
            self.assertEqual((final["plan"], final["applied"]), ([], sorted(probe["applied"] + [MIGRATION, *LATER_REFS])))
        finally:
            MigrationExecutor(connection).migrate(leaves)
