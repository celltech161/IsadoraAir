"""Immutable r0187 release contract: recurring deliveries, incomplete last MP3 frame, grouped uploads, from r0186."""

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

from . import test_r0186_release as previous
from .test_r0167_release import active_policy
from isadoraair_updater import release as trusted_release
from isadoraair_updater.executor import Executor, _strict_probe
from isadoraair_updater.migration_authorization import load_plan_authorizations

from library.models import Artist, Category, CategoryKind, RecurringDelivery, Track, TrackIntegrityCheck
from library.services.engine_restart_safety import plan_restarts_engine
from monitoring.services.release_status import installed_release_id
from updatecenter import cross_check, manifest as application_manifest, planner
from updatecenter.management.commands.updatecenter_probe import build_probe_payload


ROOT, git, repository, base = previous.ROOT, previous.git, previous.repository, previous.base
# The r0186 release commit (published main).
R0186 = "9fdc22231f0187dc221080db916fc86b08e64837"
R0186_TREE = "eda3952e8b7131b665903b2d14726651079d2e88"
# The engineering commits, newest first. The first, the direct parent, is the accepted candidate.
REVIEWED = ("9a9510122f38eae9d6dbcb9f9616f98b932782f4",
            "14fe46b24315c0e4a3d0a378eff3cfdac2b03f0a",
            "e4098a1a5ca326c1c1eff34c227726bbbca419fb",
            "84734b09cb6ece27234d398fb6cdbee649e9f841",
            "65b60fd52d3f4023178129e1c2d372bcb099dc7f")
ACCEPTED_TREE = "faf39e30cce8715d36c08c47d989d990e891245d"
MIGRATION = "library.0118_recurring_deliveries"
MANIFEST = "deploy/releases/r0187.json"
NOTES = "docs/releases/r0187.md"
GUIDES = {station: f"docs/releases/r0187_installation_{station.lower()}.md" for station in ("KOGR", "WRJE")}
#: KOGR's download scripts, another repository: a procedure of its own.
COMPANION = "docs/releases/r0187_companion_kogr.md"
RELEASE_FILES = {MANIFEST, NOTES, *GUIDES.values(), COMPANION, "updatecenter/tests/test_r0187_release.py"}
#: Every file outside documentation and tests that differs from r0186.
PRODUCT = {
    "M library/admin.py",
    "M library/management/commands/analyze_tracks.py",
    "M library/management/commands/publish_media.py",
    "M library/management/commands/sync_track_file.py",
    "A library/migrations/0118_recurring_deliveries.py",
    "M library/models.py",
    "M library/services/analysis_worker.py",
    "M library/services/audio_identity.py",
    "A library/services/deliveries.py",
    "M library/services/integrity_checks.py",
    "M library/services/media_integrity.py",
    "M library/services/media_publication.py",
    "M library/services/media_remediation.py",
    "M library/services/media_review.py",
    "M library/services/media_structure.py",
    "M library/services/range_analysis.py",
    "M library/services/tag_edits.py",
    "M library/services/waveform_cache.py",
    "M library/templates/library/import.html",
    "M library/templates/library/reconciliation.html",
    "M library/templates/library/track_detail.html",
    "M library/urls.py",
    "M library/views.py",
}
RESTARTS = ("isadoraair-gunicorn", "isadoraair-engine")
COLUMNS = ("deliveries", "keep_days", "keep_megabytes")
# Migrations introduced by later releases. They are not part of r0187's contract and are not applied at its baseline.
LATER_MIGRATIONS = (("library", "0119_upload_history"), ("library", "0120_track_split"),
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


class R0187ReleaseContractTests(SimpleTestCase):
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

    def test_history_is_linear_from_r0186_through_the_accepted_commits(self):
        self.assertEqual(git("rev-parse", f"{R0186}^{{tree}}"), R0186_TREE)
        self.assertEqual(git("rev-parse", f"{REVIEWED[0]}^{{tree}}"), ACCEPTED_TREE)
        line = [self.release, *REVIEWED, R0186]
        self.assertEqual(git("rev-list", "--parents", f"{R0186}..{self.release}").splitlines(),
                         [f"{commit} {parent}" for commit, parent in zip(line, line[1:])])      # no merges: GitHub rule on main

    def test_the_release_is_the_accepted_product_and_six_files(self):
        def changes(old, new, *paths):
            return {line.replace("\t", " ") for line in
                    git("diff", "--name-status", "--no-renames", old, new, "--", *paths).splitlines()}
        self.assertEqual(changes(REVIEWED[0], self.release), {f"A {path}" for path in RELEASE_FILES})
        self.assertEqual(changes(R0186, self.release, ".", ":!docs", ":!*.md", ":(exclude,glob)**/tests/**",
                                 f":!{MANIFEST}"), PRODUCT)

    def test_chain_identifies_r0187_only_at_introduction(self):
        self.assertEqual([entry.manifest.release_id for entry in self.chain],
                         [f"r{number:04d}" for number in range(1, 188)])
        self.assertEqual([(entry.manifest.release_id, entry.commit) for entry in self.chain[-2:]],
                         [("r0186", R0186), ("r0187", self.release)])
        self.assertEqual(installed_release_id(self.release), "r0187")
        self.assertEqual(installed_release_id(R0186), "r0186")
        for commit in REVIEWED:
            self.assertIsNone(installed_release_id(commit), commit)
        paths = ("deploy/releases", "deploy/migration_authorizations")
        before = git("ls-tree", "-r", R0186, "--", *paths).splitlines()
        after = git("ls-tree", "-r", self.release, "--", *paths).splitlines()
        self.assertEqual([line for line in after if line.partition("\t")[2] != MANIFEST], before)

    def test_manifest_declares_the_migration_and_two_restarts(self):
        manifest = application_manifest.validate_manifest_dict(self.manifest, source_label=MANIFEST)
        self.assertEqual((manifest.release_id, manifest.previous_release_id, manifest.minimum_updater_protocol_version),
                         ("r0187", "r0186", 5))
        self.assertEqual(self.manifest["minimum_supported_release_id"], "r0186")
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
            manifest, self.release, ROOT, planner.app_label_paths_for_checkout(ROOT), R0186,
        )), [])

    def test_trusted_plan_restarts_gunicorn_and_the_engine_and_needs_no_manual_step(self):
        plan = trusted_release.derive_plan(self.repo, self.release, R0186, "r0187", known_units=self.units)
        self.assertEqual((plan.installed_release_id, plan.installed_commit, plan.target_commit, plan.releases_in_plan),
                         ("r0186", R0186, self.release, ("r0187",)))
        self.assertEqual(plan.services_requiring_restart, RESTARTS)
        self.assertTrue(plan_restarts_engine(plan))
        self.assertEqual((plan.migrations_required, plan.migration_compatibility), ((MIGRATION,), "additive"))
        self.assertEqual(load_plan_authorizations(self.repo, self.release, plan), {})     # none needed
        self.assertEqual(trusted_release.manual_blockers(plan, known_units=self.units), ())
        for field in (*base.EMPTY_FIELDS, *base.FALSE_FIELDS, "protected_runtime", "protected_runtime_transition"):
            self.assertFalse(getattr(plan, field), field)

    def test_no_unit_static_or_dependency_changes(self):
        self.assertEqual(git("diff", "--name-only", R0186, self.release, "--", "deploy", f":!{MANIFEST}", "static",
                             ":(glob)**/static/**", ":(glob)**/requirements*.txt"), "")

    def test_protected_runtime_stays_at_generation_16(self):
        descriptor = json.loads(self.blob("deploy/updater_runtime/protected-runtime-descriptor.json"))
        self.assertEqual((descriptor["generation"], descriptor["manifest_protocol_version"]), (16, 5))
        for path in ("deploy/updater_runtime", "deploy/updater_attestations", "deploy/updater_bootstrap"):
            self.assertEqual(git("rev-parse", f"{self.release}:{path}"), git("rev-parse", f"{R0186}:{path}"), path)

    def test_the_services_that_go_on_did_not_change(self):
        """Why the Active Message worker, the Aircheck recorder and Monitoring are not restarted."""
        self.assertEqual(git("diff", "--name-only", R0186, self.release, "--", "active_messages", "aircheck", "monitoring", "rbds",
                             "encoders", "isadoraair", "weather", "spoken"), "")
        users = git("grep", "-lE", "services.*deliveries|RecurringDelivery", self.release, "--", "*.py", ":!docs",
                    ":(exclude,glob)**/tests/**").replace(f"{self.release}:", "").splitlines()
        self.assertTrue(users and all(path.startswith("library/") for path in users), users)

    def test_a_delivery_never_approves_holds_releases_or_analyzes(self):
        body = self.blob("library/services/deliveries.py")
        self.assertNotRegex(body, r"ready2air|MediaReview|request_analysis|TrackAnalysisJob")
        migration = self.blob("library/migrations/0118_recurring_deliveries.py")
        self.assertNotRegex(migration, r"RunPython|RunSQL|AlterField|Remove|Delete")
        models = self.blob("library/models.py")
        self.assertIn("choices=Deliveries.choices, default=Deliveries.PLAYABLE", models)
        self.assertIn("default=14, null=True", models)
        self.assertIn("default=2000, null=True", models)

    def test_release_documents_carry_the_contract(self):
        notes = " ".join(self.blob(NOTES).replace("**", "").split())
        for text in (R0186, MIGRATION, "Existing Tracks are not touched", "never interrupted", "never releases a hold",
                     "no migration authorization is needed", "They come after r0187", "for 14 days and up to 2,000 MB", "30-minute fallback timer",
                     "Active Message worker, the Manual Aircheck recorder and Monitoring", "does not prove that a recording is complete",
                     "OGRemote uploads are not inspected before they are processed", "Persistent browser import results", "FLAC-G",
                     "integrity census", "BULK_TAGS.md", "Bit Rate in Track Detail", "iPortal", "Bucket 3"):
            self.assertIn(text, notes, text)
        for station, path in GUIDES.items():
            with self.subTest(station=station):
                raw = self.blob(path)
                guide = " ".join(raw.replace("**", "").split())
                for text in (R0186, MIGRATION, f"This guide is for {station} only", "needs its own authorization", "the audio engine",
                             "Updates go forward only", "finish with both started again", "This does not stop an analysis that is running",
                             "Do not start the Update Center job until this prints `inactive`", "must still print `inactive`",
                             "[X] 0118_recurring_deliveries", "Gunicorn and the engine have a new PID", "the same held Tracks",
                             "deliveries: playable | keep: 14 days, 2000 MB | open: 0 | refused: 0", "nothing is analyzed again",
                             "Prefer playable fresh audio", "Do not check out r0186 by hand", "do not reverse the migration",
                             "following numbered release", "30-minute fallback timer"):
                    self.assertIn(text, guide, text)
                order = [raw.index(text) for text in (
                    "stop isadoraair-analyze.path isadoraair-analyze.timer", "is-active isadoraair-analyze.service",
                    "stop isadoraair-analyze.service", "TrackAnalysisJob", "## 2. Install and verify", "showmigrations library",
                    "start isadoraair-analyze.path isadoraair-analyze.timer", "## 4. Qualification", "## 5. Recovery")]
                self.assertEqual(order, sorted(order))
        texts = {name: " ".join(self.blob(path).replace("**", "").split())
                 for name, path in (*GUIDES.items(), ("companion", COMPANION))}
        for text in ("at least 101 files", "Do not import files only for this", "r0187_companion_kogr.md"):
            self.assertIn(text, texts["KOGR"], text)
        for text in ("This is no campaign", "whose only finding is its incomplete last frame", "still Needs Review", "not say *Excellent*",
                     "the decision and Ready to Air are the same", "Cue Out on air, when practical"):
            self.assertIn(text, texts["WRJE"], text)
        for text in ("not part of the r0187 installation", "r0187 first, the scripts second", "c3f97d81651e93d98dffab17b7fa9146be1bd7b8",
                     "Do not start a script by hand", "First natural run of each script", "syndicated-kin", "syndicated-enhanced"):
            self.assertIn(text, texts["companion"], text)
        for path in (*GUIDES.values(), COMPANION):
            for block in re.findall(r"```bash\n(.*?)```", self.blob(path), re.S):
                subprocess.run(["bash", "-n"], input=block, text=True, check=True)


class R0187GuideCommandTests(TestCase):
    def test_the_read_only_programs_of_the_guides_run(self):
        """They use the new table and cannot run at a station before the update."""
        for path, count, answers in (
                (GUIDES["KOGR"], 1, ()), (GUIDES["WRJE"], 2, ("0 found",)), (COMPANION, 1, ("0 deliveries with a finding",))):
            raw = git("show", f"{release_identity()}:{path}")
            programs = re.findall(r"<<'EOF'\n(.*?)\nEOF", raw, re.S)
            self.assertEqual(len(programs), count, path)
            said = io.StringIO()
            for program in programs:
                with contextlib.redirect_stdout(said):
                    exec(compile(program, path, "exec"), {})
            for text in answers if path == COMPANION else (
                    "approval: report | deliveries: playable | keep: 14 days, 2000 MB | open: 0 | refused: 0", *answers):
                self.assertIn(text, said.getvalue())

    def test_the_guides_list_what_they_promise(self):
        kind, _ = CategoryKind.objects.get_or_create(code="music", defaults={"name": "Music"})
        category = Category.objects.create(code="Example", name="Example", kind=kind)
        track = Track.objects.create(title="Cut", artist=Artist.objects.create(name="Example"), category=category, format="mp3",
                                     filepath="/nonexistent/cut.mp3", ready2air=True)
        TrackIntegrityCheck.objects.create(track=track, state="done", requested_at=timezone.now(), report={"only_last_frame": True})
        RecurringDelivery.objects.create(folder="0" * 32, program="Example Hour", paths=["Example/one.mp3"], state="refused",
                                         reason="It ends too early.", created_at=timezone.now(), evidence={"1": [{"text": "Audio is missing."}]})
        said = io.StringIO()
        for path in (GUIDES["WRJE"], COMPANION):
            for program in re.findall(r"<<'EOF'\n(.*?)\nEOF", git("show", f"{release_identity()}:{path}"), re.S):
                with contextlib.redirect_stdout(said):
                    exec(compile(program, path, "exec"), {})
        for text in ("refused: 1", f"Track {track.pk} | ready: True | decision: none | cue out: None",
                     "Example Hour | Refused | first copy: Audio is missing. | It ends too early."):
            self.assertIn(text, said.getvalue())


class R0187MigrationContractTests(TransactionTestCase):
    def test_protected_probe_classifies_applies_and_changes_no_track(self):
        release = release_identity()
        repo = repository()
        units = trusted_release.resolve_known_managed_units(active_policy=active_policy())
        plan = trusted_release.derive_plan(repo, release, R0186, "r0187", known_units=units)
        executor = MigrationExecutor(connection)
        leaves = executor.loader.graph.leaf_nodes()
        node = tuple(MIGRATION.split(".", 1))
        baseline = sorted(set(leaves) - {node, *LATER_MIGRATIONS} | {("library", "0117_media_remediation")})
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
            apps.get_model("library", "MediaAdmissionConfig").objects.create(pk=1, approval="review")
            before = list(tracks.order_by("pk").values()), list(jobs.order_by("pk").values())
            raw = build_probe_payload(release_id="r0187", target_commit=release)
            probe = _strict_probe(json.dumps(raw).encode(), review_context=True)
            self.assertEqual(probe["manifest_sha256"], hashlib.sha256((ROOT / MANIFEST).read_bytes()).hexdigest())
            # The probe describes the whole checkout, which may be newer than r0187.
            self.assertEqual(sorted(entry["ref"] for entry in probe["plan"]), sorted((MIGRATION, *LATER_REFS)))
            probe = dict(probe, plan=[entry for entry in probe["plan"] if entry["ref"] == MIGRATION],
                         nodes={ref: parents for ref, parents in probe["nodes"].items() if ref not in LATER_REFS},
                         manual_operations=[entry for entry in probe["manual_operations"] if entry["ref"] not in LATER_REFS])
            operations = probe["plan"][0]["operations"]
            self.assertEqual([(entry["operation"], entry["classification"]) for entry in operations],
                             [("CreateModel", "additive"), *[("AddField", "additive")] * 3])
            self.assertEqual((probe["manual_operations"], probe["conflicts"]), ([], {}))
            current = {"nodes": {ref: parents for ref, parents in probe["nodes"].items() if ref != MIGRATION}}
            verifier = Executor.__new__(Executor)
            verifier.repository = repo
            verifier.approval_store = Mock()
            verifier.approval_store.find.return_value = None
            self.assertEqual(list(verifier._validate_target_schema(
                plan, probe, current, "r0187-fixture", migration_already_started=False, trusted_tip=release,
            )), [MIGRATION])
            self.assertEqual(verifier.last_authorization_source, "not_required")
            verifier.approval_store.find.assert_not_called()

            MigrationExecutor(connection).migrate(leaves)
            # No Track and no job changed, also not the failed one, and nobody decided anything.
            self.assertEqual((list(tracks.order_by("pk").values()), list(jobs.order_by("pk").values())), before)
            from library.models import MediaAdmissionConfig
            config = MediaAdmissionConfig.objects.get()
            self.assertEqual((config.approval, *(getattr(config, name) for name in COLUMNS)), ("review", "playable", 14, 2000))
            with connection.cursor() as cursor:
                cursor.execute("SELECT count(*) FROM library_recurringdelivery")
                self.assertEqual(cursor.fetchone(), (0,))
            # A service still running r0186 goes on: its own models write and delete Tracks.
            self.assertEqual(tracks.filter(pk=rows[1].pk).update(ready2air=True), 1)
            tracks.filter(pk=rows[2].pk).delete()
            apps.get_model("library", "MediaAdmissionConfig").objects.filter(pk=1).update(approval="report")
            tracks.create(title="Later", artist=artist, category=category, filepath="/nonexistent/later.flac", ready2air=True)
            final = build_probe_payload(release_id="r0187", target_commit=release)
            self.assertEqual((final["plan"], final["applied"]), ([], sorted(probe["applied"] + [MIGRATION, *LATER_REFS])))
        finally:
            MigrationExecutor(connection).migrate(leaves)
