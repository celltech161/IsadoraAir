"""Immutable r0195 release contract: integrity evidence of the whole Library and a census on request, from r0194."""

import contextlib
import hashlib
import io
import json
import os
import re
import subprocess
from unittest.mock import Mock, patch

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.db.models import F
from django.test import SimpleTestCase, TestCase, TransactionTestCase
from django.utils import timezone

from . import test_r0194_release as previous
from .test_r0167_release import active_policy
from isadoraair_updater import release as trusted_release
from isadoraair_updater.chain import SinglePassRepository
from isadoraair_updater.executor import Executor, _strict_probe
from isadoraair_updater.migration_authorization import load_plan_authorizations
from isadoraair_updater.process import CommandRunner

from library.models import Artist, Category, CategoryKind, Track
from library.services.engine_restart_safety import plan_restarts_engine
from monitoring.services.release_status import installed_release_id
from updatecenter import cross_check, manifest as application_manifest, planner
from updatecenter.management.commands.updatecenter_probe import build_probe_payload


ROOT, git, repository, base = previous.ROOT, previous.git, previous.repository, previous.base
raw, changes = previous.raw, previous.changes
# The r0194 release commit (published main).
R0194 = "8fa40891a18d068a68993ce2302d77c2dfbd6a97"
R0194_TREE = "0150cd41a090e0811e329a7fdc84d87bc5990fc1"
# The engineering commits, newest first. The first, the direct parent, is the accepted candidate.
REVIEWED = ("1bf78f02041694d919ea54a1504d5566e36ad350",
            "fbbf7fa50fee04b53ad3ab3e710d41b76f15bdae",
            "32d8e6047d57d46d2db4bb14a651d294b7329a0f",
            "3314e0cf6b9fc24cde68fd64ec5d160cebea2e73",
            "751ec3e4da35d44bcf0ce25c9cd52fc3c8574a97",
            "193f5f3e39b44c53461984f81dcca0c0cf088b1d",
            "97b46e6415a51ced7e9c7eb6f61e5c786f98c27f",
            "a3040f5ef3b975ee044a64fb16856fd2994f374b",
            "ab51c01ddab971f54e304558fb53e3f3964fa4ee",
            "9ade37b9f5dcc7138f84628cd3f60219e0fa2cfe",
            "862d943152230bcd5e8d23061d9fa7ce99ee2d02",
            "ab43d5fbf10625876f5833994d9049d4ac94aca5",
            "25627975110f6a1453ea78e0149450382eded7da",
            "6fbbb21067b1e50271f5046f7dce7cdb69fbff0e",
            "5368b1853259f8501a7ff39d148820f1b216faa4",
            "6e7c7904473ce04cf869a5941bc477f7dee966cd",
            "87d7f7d9fa98091a88dba9546c0e6a116ae5b53b")
ACCEPTED_TREE = "e1023ec49af75dc924346f920714addb9e847610"
MIGRATION = "library.0121_integrity_census"
MANIFEST = "deploy/releases/r0195.json"
NOTES = "docs/releases/r0195.md"
GUIDES = {station: f"docs/releases/r0195_installation_{station.lower()}.md" for station in ("KOGR", "WRJE")}
RELEASE_FILES = {MANIFEST, NOTES, *GUIDES.values(), "updatecenter/tests/test_r0195_release.py"}
#: Every file outside documentation and tests that differs from r0194.
PRODUCT = {
    "M library/management/commands/analyze_audio_gap.py",
    "M library/management/commands/import_songs.py",
    "M library/management/commands/reconcile_library.py",
    "M library/management/commands/sync_track_file.py",
    "A library/migrations/0121_integrity_census.py",
    "M library/models.py",
    "M library/services/analysis_worker.py",
    "A library/services/integrity_census.py",
    "M library/services/integrity_checks.py",
    "A library/services/integrity_evidence.py",
    "M library/services/library_reconciliation.py",
    "M library/services/media_review.py",
    "A library/templates/library/_integrity_evidence.html",
    "M library/templates/library/reconciliation.html",
    "M library/urls.py",
    "M library/views.py",
}
RESTARTS = ("isadoraair-gunicorn",)
# Migrations introduced by later releases. They are not part of r0195's contract and are not applied at its baseline.
LATER_MIGRATIONS = (("library", "0122_waveform_refresh"), ("library", "0123_registration_source"),
                    ("library", "0124_analysis_backend_retired"), ("library", "0125_deleted_track_file"),
                    ("library", "0126_rotation_policy_new_music"), ("library", "0127_default_weight_two"), ("library", "0128_logitem_new_music_selection"),
                    ("library", "0129_hybrid_promotion"))
LATER_REFS = tuple(f"{app}.{name}" for app, name in LATER_MIGRATIONS)


def release_identity():
    commits = git("log", "--full-history", "--no-renames", "--diff-filter=A", "--format=%H",
                  "HEAD", "--", MANIFEST).splitlines()
    assert len(commits) == 1, f"{MANIFEST} introduction commits: {commits!r}"
    return commits[0]


class R0195ReleaseContractTests(SimpleTestCase):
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

    def test_history_is_linear_from_r0194_through_the_reviewed_commits(self):
        self.assertEqual(git("rev-parse", f"{R0194}^{{tree}}"), R0194_TREE)
        self.assertEqual(git("rev-parse", f"{REVIEWED[0]}^{{tree}}"), ACCEPTED_TREE)
        line = [self.release, *REVIEWED, R0194]
        self.assertEqual(git("rev-list", "--parents", f"{R0194}..{self.release}").splitlines(),
                         [f"{commit} {parent}" for commit, parent in zip(line, line[1:])])      # no merges: GitHub rule on main

    def test_the_release_is_the_reviewed_product_and_five_files(self):
        self.assertEqual(changes(REVIEWED[0], self.release), {f"A {path}" for path in RELEASE_FILES})
        self.assertEqual(changes(R0194, self.release, ".", ":!docs", ":!*.md", ":(exclude,glob)**/tests/**", f":!{MANIFEST}"), PRODUCT)

    def test_chain_identifies_r0195_only_at_introduction(self):
        for chain in (self.chain, trusted_release.load_chain(repository(), self.release)):
            self.assertEqual([entry.manifest.release_id for entry in chain], [f"r{number:04d}" for number in range(1, 196)])
            self.assertEqual([(entry.manifest.release_id, entry.commit) for entry in chain[-2:]],
                             [("r0194", R0194), ("r0195", self.release)])
        self.assertEqual((installed_release_id(self.release), installed_release_id(R0194)), ("r0195", "r0194"))
        for commit in REVIEWED:
            self.assertIsNone(installed_release_id(commit), commit)
        self.assertEqual(changes(R0194, self.release, "deploy/releases", "deploy/migration_authorizations", "deploy/updater_attestations"),
                         {f"A {MANIFEST}"})

    def test_manifest_declares_one_restart_and_one_additive_migration(self):
        manifest = application_manifest.validate_manifest_dict(self.manifest, source_label=MANIFEST)
        self.assertEqual((manifest.release_id, manifest.previous_release_id, manifest.minimum_updater_protocol_version),
                         ("r0195", "r0194", 5))
        self.assertEqual(self.manifest["minimum_supported_release_id"], "r0194")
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
            manifest, self.release, ROOT, planner.app_label_paths_for_checkout(ROOT), R0194,
        )), [])

    def test_trusted_plan_restarts_gunicorn_only_and_needs_no_manual_step(self):
        plans = [trusted_release.derive_plan(repo, self.release, R0194, "r0195", known_units=self.units) for repo in (self.repo, repository())]
        plan = plans[0]
        self.assertEqual(plan, plans[1])
        self.assertEqual((plan.installed_release_id, plan.installed_commit, plan.target_commit, plan.releases_in_plan),
                         ("r0194", R0194, self.release, ("r0195",)))
        self.assertEqual(plan.services_requiring_restart, RESTARTS)
        self.assertFalse(plan_restarts_engine(plan))
        self.assertEqual((tuple(plan.migrations_required), plan.migration_compatibility), ((MIGRATION,), "additive"))
        self.assertEqual(load_plan_authorizations(self.repo, self.release, plan), {})
        self.assertEqual(trusted_release.manual_blockers(plan, known_units=self.units), ())
        for field in (*base.EMPTY_FIELDS, *base.FALSE_FIELDS, "protected_runtime", "protected_runtime_transition"):
            self.assertFalse(getattr(plan, field), field)

    def test_an_older_station_is_told_to_install_r0194_first(self):
        with self.assertRaises(trusted_release.ReleaseError):
            trusted_release.derive_plan(self.repo, self.release, previous.R0193, "r0195", known_units=self.units)

    def test_protected_updater_units_static_and_dependencies_are_unchanged(self):
        """Generation 17 stays, so the recovery payload stays current."""
        for path in ("deploy/updater_runtime", "deploy/updater_attestations", "deploy/updater_bootstrap"):
            self.assertEqual(git("rev-parse", f"{self.release}:{path}"), git("rev-parse", f"{R0194}:{path}"), path)
        self.assertEqual(changes(R0194, self.release, "static", "deploy/*.service", "deploy/*.timer", "deploy/*.path", "deploy/*.conf",
                                 ":(glob)**/static/**", ":(glob)**/requirements*.txt"), set())
        self.assertEqual(changes(R0194, self.release, ":(glob)**/migrations/**"), {"A library/migrations/0121_integrity_census.py"})

    def test_the_playout_the_streams_and_the_diagnostic_instruments_are_those_of_r0194(self):
        """None of the services that keep running needs the new code: only the model definitions they load gained a table."""
        for path in ("library/services/engine.py", "encoders", "aircheck", "monitoring", "hardware", "rbds", "weather", "active_messages", "spoken", "production",
                     "library/services/audio_gap_history.py", "library/services/audio_gap_events.py", "library/management/commands/collect_audio_gap.py"):
            self.assertEqual(git("rev-parse", f"{self.release}:{path}"), git("rev-parse", f"{R0194}:{path}"), path)

    def test_the_census_is_limited_and_needs_the_lowest_priority(self):
        source = self.blob("library/services/integrity_census.py")
        for text in ("DEFAULT_FILES, DEFAULT_MINUTES = 200, 60", "os.setpriority(os.PRIO_PROCESS, thread, 19)", '[IONICE, "-c3", "-p", str(thread)]',
                     'startswith(b"idle")'):
            self.assertIn(text, source, text)

    def test_release_documents_carry_the_contract(self):
        notes = " ".join(self.blob(NOTES).replace("**", "").split())
        for text in (R0194, MIGRATION, "The audio engine and the encoders keep running", "The recovery payload stays current", "Nobody stops or starts them",
                     "All of this only reports", "no sign of damaged audio", "Only the report changed", "as old as the last scan",
                     "FLAC discrepancies that only an earlier scan saw", "still ignores the file's change time", "nor on a mechanical disk",
                     "Recovery is forward only", "FLAC-G", "R9", "R8", "retirement of the legacy analyzer", "Tiers 2 and 3", "roadmap 1.24"):
            self.assertIn(text, notes, text)
        for station, path in GUIDES.items():
            with self.subTest(station=station):
                text_of = self.blob(path)
                guide = " ".join(text_of.replace("**", "").replace("> ", "").split())
                for text in (R0194, f"This guide is for {station} only", "needs its own authorization", "Without all four, stop",
                             "The audio engine and the encoders are not restarted", "Do not stop the analyzer or the backup timer", "No upload is in progress",
                             "Without a successful backup, stop", "the recovery payload is not refreshed", "Only Gunicorn has a new `MainPID`",
                             "Those of the engine and of the encoders are unchanged", "back by themselves", "No census of the whole Library is part of the acceptance",
                             "Decide nothing for the sake of this test", "`nice 19`", "0 files", "must print nothing", "Do not upload only for this",
                             "Never delete `analyzer.hold`", "Updates go forward only"):
                    self.assertIn(text, guide, text)
                self.assertEqual("mechanical disk" in guide, station == "WRJE")
                self.assertNotRegex(text_of, r"systemctl (stop|start|restart|mask|disable) isadoraair-(analyze|backup|engine|encoders)")
                order = [text_of.index(text) for text in (
                    "## 1. Before", "tee ~/r0195-services-before.txt", "tee ~/r0195-units-before.txt", "## 2. Install", "## 3. Verify the update",
                    "sha256sum /opt/isadoraair/deploy/releases/r0195.json", "showmigrations library", "tee ~/r0195-services-after.txt",
                    "tee ~/r0195-units-after.txt", "## 4. The integrity evidence", "**Run reconciliation**", "## 5. A small census",
                    "> ~/r0195-tracks-before.txt", "**Start a census**", "> ~/r0195-tracks-after.txt", "## 6. Station acceptance", "## 7. If something does not work")]
                self.assertEqual(order, sorted(order))
                for block in re.findall(r"```bash\n(.*?)```", text_of, re.S):
                    subprocess.run(["bash", "-n"], input=block, text=True, check=True)

    def test_what_the_guides_look_for_is_what_the_pages_say(self):
        for path, texts in {
            "library/templates/library/reconciliation.html": ("Files and duplicates", "Run reconciliation", "Media review", "Integrity evidence", "Files at most",
                                                              "Minutes at most", "Start a census"),
            "library/templates/library/_integrity_evidence.html": ("Paused: its allowance is used.", "'Paused.'", "Cancelled. Its answers are kept.", "'Finished.'",
                                                                   "of them from before", "This allowance:", "'Pause'", "'Continue'", "'Cancel the census'",
                                                                   "Waiting: an update holds the analyzer."),
            "library/services/integrity_evidence.py": ("Checked as it is now", "Waveform not read yet", "Older waveform", '"Current"', '"Outdated"', '"Unknown"'),
            "library/services/integrity_census.py": ("No Track matches", "The low processor priority", "The low disk priority"),
            "library/services/media_review.py": ("FLAC verification",),
        }.items():
            for text in texts:
                self.assertIn(text, self.blob(path), path)


class R0195GuideCommandTests(TestCase):
    def test_the_read_only_program_of_the_guides_runs_and_notices_a_change(self):
        kind, _ = CategoryKind.objects.get_or_create(code="music", defaults={"name": "Music"})
        category = Category.objects.create(code="Example", name="Example", kind=kind)
        track = Track.objects.create(title="1", artist=Artist.objects.create(name="Example"), category=category, filepath="/nonexistent/1.flac")
        for path in GUIDES.values():
            programs = re.findall(r"manage\.py shell -v 0 -c '([^']*)'", git("show", f"{release_identity()}:{path}"))
            self.assertEqual((len(programs), len(set(programs))), (2, 1), path)

            def said():
                out = io.StringIO()
                with contextlib.redirect_stdout(out), patch.dict(os.environ, CATEGORY="Example"):
                    exec(compile(programs[0], path, "exec"), {})
                return out.getvalue()
            before = said()
            self.assertIn("Tracks: 1\n", before)
            self.assertIn(f"{track.pk} ready False | decisions", before)
            Track.objects.filter(pk=track.pk).update(play_count=F("play_count") + 1)            # what playing does is no difference
            self.assertEqual(said(), before)
            for changed in ("outro_starts_seconds = coalesce(outro_starts_seconds, 0) + 1", "ready2air = NOT ready2air"):
                with connection.cursor() as cursor:                                             # past the guard of the cue points
                    cursor.execute(f"UPDATE library_track SET {changed} WHERE id = %s", [track.pk])
                self.assertNotEqual(said(), before, changed)
                before = said()
            Track.objects.filter(pk=track.pk).update(ready2air=False)


class R0195MigrationContractTests(TransactionTestCase):
    def test_protected_probe_classifies_applies_and_keeps_what_is_recorded(self):
        release = release_identity()
        repo = repository()
        units = trusted_release.resolve_known_managed_units(active_policy=active_policy())
        plan = trusted_release.derive_plan(repo, release, R0194, "r0195", known_units=units)
        executor = MigrationExecutor(connection)
        leaves = executor.loader.graph.leaf_nodes()
        node = tuple(MIGRATION.split(".", 1))
        baseline = sorted(set(leaves) - {node, *LATER_MIGRATIONS} | {("library", "0120_track_split")})
        try:
            executor.migrate(baseline)
            apps = executor.loader.project_state(baseline).apps
            kind, _ = apps.get_model("library", "CategoryKind").objects.get_or_create(code="music", defaults={"name": "Music"})
            category = apps.get_model("library", "Category").objects.create(code="Example", name="Example", kind=kind)
            artist = apps.get_model("library", "Artist").objects.create(name="Example")
            tracks, checks, reviews = [apps.get_model("library", name).objects for name in ("Track", "TrackIntegrityCheck", "MediaReview")]
            now = timezone.now()
            track = tracks.create(title="1", artist=artist, category=category, filepath="/nonexistent/1.flac", ready2air=True, cue_in_seconds=1.5)
            checks.create(track=track, state="done", requested_at=now, finished_at=now, source={"path": "/nonexistent/1.flac"}, report={"status": "inspected"})

            def recorded():
                return [list(model.order_by("pk").values()) for model in (tracks, checks, reviews)]
            before = recorded()
            raw_probe = build_probe_payload(release_id="r0195", target_commit=release)
            probe = _strict_probe(json.dumps(raw_probe).encode(), review_context=True)
            self.assertEqual(probe["manifest_sha256"], hashlib.sha256((ROOT / MANIFEST).read_bytes()).hexdigest())
            # The probe describes the whole checkout, which may be newer than r0195.
            self.assertEqual(sorted(entry["ref"] for entry in probe["plan"]), sorted((MIGRATION, *LATER_REFS)))
            probe = dict(probe, plan=[entry for entry in probe["plan"] if entry["ref"] == MIGRATION],
                         nodes={ref: parents for ref, parents in probe["nodes"].items() if ref not in LATER_REFS},
                         manual_operations=[entry for entry in probe["manual_operations"] if entry["ref"] not in LATER_REFS])
            self.assertEqual([(entry["operation"], entry["classification"]) for entry in probe["plan"][0]["operations"]],
                             [("CreateModel", "additive")])
            self.assertEqual((probe["manual_operations"], probe["conflicts"]), ([], {}))
            current = {"nodes": {ref: parents for ref, parents in probe["nodes"].items() if ref != MIGRATION}}
            verifier = Executor.__new__(Executor)
            verifier.repository = repo
            verifier.approval_store = Mock()
            verifier.approval_store.find.return_value = None
            self.assertEqual(list(verifier._validate_target_schema(
                plan, probe, current, "r0195-fixture", migration_already_started=False, trusted_tip=release,
            )), [MIGRATION])
            self.assertEqual(verifier.last_authorization_source, "not_required")
            verifier.approval_store.find.assert_not_called()

            MigrationExecutor(connection).migrate(leaves)
            # Nothing recorded changed, and no census is open.
            self.assertEqual(recorded(), before)
            with connection.cursor() as cursor:
                cursor.execute("SELECT count(*) FROM library_integritycensus")
                self.assertEqual(cursor.fetchone(), (0,))
            # A service still running r0194 goes on reading, saving and deleting its own rows.
            tracks.filter(pk=track.pk).update(play_count=1)
            checks.all().delete()
            tracks.filter(pk=track.pk).delete()
            final = build_probe_payload(release_id="r0195", target_commit=release)
            self.assertEqual((final["plan"], final["applied"]), ([], sorted(probe["applied"] + [MIGRATION, *LATER_REFS])))
        finally:
            MigrationExecutor(connection).migrate(leaves)
