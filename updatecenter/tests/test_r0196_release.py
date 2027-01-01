"""Immutable r0196 release contract: Refresh Waveform, one way into the Library, guarded conversion and registration, from r0195.

R is one release commit on the accepted candidate. C, its direct child, adds only the migration authorization."""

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
from django.db.migrations.loader import MigrationLoader
from django.db.models import F
from django.test import SimpleTestCase, TestCase, TransactionTestCase
from django.utils import timezone

from . import test_r0195_release as previous
from .test_r0167_release import active_policy
from isadoraair_updater import release as trusted_release
from isadoraair_updater.chain import SinglePassRepository
from isadoraair_updater.executor import ExecutionError, Executor, _strict_probe
from isadoraair_updater.migration_authorization import load_plan_authorizations
from isadoraair_updater.process import CommandRunner

from library.models import Artist, Category, CategoryKind, Track
from library.services.engine_restart_safety import plan_restarts_engine
from monitoring.services.release_status import installed_release_id
from updatecenter import cross_check, manifest as application_manifest, migration_authorization, planner
from updatecenter.management.commands.updatecenter_probe import build_probe_payload


ROOT, git, repository, base = previous.ROOT, previous.git, previous.repository, previous.base
raw, changes = previous.raw, previous.changes
# The r0195 release commit (published main).
R0195 = "8b0f1f36dd8a1471c2c11b66e730fc52e993486e"
R0195_TREE = "a6ab0e5a81dc27b92eaba8fd6491a22183ca3ead"
# The engineering commits, newest first. The first, the direct parent, is the accepted candidate.
REVIEWED = ("847188723c2ce341e7d19396359fbd45e965b064",
            "3d6ed34fe638520649ac13427703d6860de12eb2",
            "011418caa33535dbd0c40c4f9ef329c904048bdb",
            "d082d00f836544b8239a73660d5dc6c6577c599b",
            "8710aff5d1a950addffc7017432ee88a4b0fd737",
            "a736da0f995410bd49d802c4e08449edf2a15222",
            "fd40df5a88bb8d2963307cad8f089d0613ca6ff0",
            "3a6e0a484a600db09306e7354e05823cca4c4c4c",
            "b569924b221fdec37ae88e0e839dea51b1ef70f2",
            "d7cdf4d884052df93470bdbb9ad68416985c1559",
            "a0c31b78d771c8fafbf441f2f2a2f706f9a81b53",
            "78b5465bd91a2c6ee72ba356839dcc294abc69a9",
            "a75a426cb1947069ee2134ddd142ec2ca067abd8",
            "488b3ed212cb5806fbed57869bae662ae4b30a06",
            "0f3af2bab7b0531224911408e7b7f58f8c4f9269",
            "70e52951d666633a29ac9daf21b554522450b209",
            "4cba1fa5425b49e0468d6aafc1babdf802a6f089")
ACCEPTED_TREE = "00cd5e40a5cc1b47a229c1957b3cae4ae6094889"
MIGRATIONS = ("library.0122_waveform_refresh", "library.0123_registration_source")
MIGRATION_SHA256 = "4237f1db2bac7e156c529371e4c43b962102309ab27503c4cab68615469fdf6e"
#: The two columns with a default in the database. The updater does not accept those by itself; the companion names exactly them.
MANUAL = [(0, "AddField", "kind"), (1, "AddField", "refresh_only")]
IDENTITIES = frozenset((MIGRATIONS[0], MIGRATION_SHA256, index, operation, "manual") for index, operation, _ in MANUAL)
MANIFEST = "deploy/releases/r0196.json"
COMPANION = "deploy/migration_authorizations/r0196.json"
NOTES = "docs/releases/r0196.md"
GUIDES = {station: f"docs/releases/r0196_installation_{station.lower()}.md" for station in ("KOGR", "WRJE")}
RELEASE_FILES = {MANIFEST, NOTES, *GUIDES.values(), "updatecenter/tests/test_r0196_release.py"}
#: Every file outside documentation and tests that differs from r0195.
PRODUCT = {
    "M isadoraair/test_runner.py",
    "M library/management/commands/analyze_tracks.py",
    "M library/management/commands/fix_unknown_artists.py",
    "M library/management/commands/import_songs.py",
    "A library/migrations/0122_waveform_refresh.py",
    "A library/migrations/0123_registration_source.py",
    "M library/models.py",
    "M library/services/analysis_jobs.py",
    "M library/services/analysis_worker.py",
    "M library/services/analyzer_admission.py",
    "A library/services/flac_conversion.py",
    "M library/services/integrity_census.py",
    "M library/services/integrity_evidence.py",
    "M library/services/library_reconciliation.py",
    "A library/services/library_registration.py",
    "A library/services/media_analysis.py",
    "A library/services/media_import.py",
    "M library/services/media_publication.py",
    "M library/services/media_review.py",
    "A library/services/waveform_refresh.py",
    "M library/templates/library/_integrity_evidence.html",
    "M library/templates/library/_media_review.html",
    "M library/templates/library/reconciliation.html",
    "M library/templates/library/track_detail.html",
    "M library/urls.py",
    "M library/views.py",
}
RESTARTS = ("isadoraair-gunicorn",)
# Migrations introduced by later releases. They are not part of r0196's contract and are not applied at its baseline.
LATER_MIGRATIONS = (("library", "0124_analysis_backend_retired"), ("library", "0125_deleted_track_file"),
                    ("library", "0126_rotation_policy_new_music"), ("library", "0127_default_weight_two"), ("library", "0128_logitem_new_music_selection"),
                    ("library", "0129_hybrid_promotion"))
LATER_REFS = tuple(f"{app}.{name}" for app, name in LATER_MIGRATIONS)


def introducing(path):
    commits = git("log", "--full-history", "--no-renames", "--diff-filter=A", "--format=%H", "HEAD", "--", path).splitlines()
    assert len(commits) <= 1, f"{path} introduction commits: {commits!r}"
    return commits[0] if commits else None


def release_identity():
    commit = introducing(MANIFEST)
    assert commit, "r0196 has not been committed"
    return commit


class R0196ReleaseContractTests(SimpleTestCase):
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

    def test_history_is_linear_from_r0195_through_the_reviewed_commits(self):
        self.assertEqual(git("rev-parse", f"{R0195}^{{tree}}"), R0195_TREE)
        self.assertEqual(git("rev-parse", f"{REVIEWED[0]}^{{tree}}"), ACCEPTED_TREE)
        line = [self.release, *REVIEWED, R0195]
        self.assertEqual(git("rev-list", "--parents", f"{R0195}..{self.release}").splitlines(),
                         [f"{commit} {parent}" for commit, parent in zip(line, line[1:])])      # no merges: GitHub rule on main

    def test_the_release_is_the_reviewed_product_and_five_files(self):
        self.assertEqual(changes(REVIEWED[0], self.release), {f"A {path}" for path in RELEASE_FILES})
        self.assertEqual(changes(R0195, self.release, ".", ":!docs", ":!*.md", ":(exclude,glob)**/tests/**", f":!{MANIFEST}"), PRODUCT)

    def test_chain_identifies_r0196_only_at_introduction(self):
        for chain in (self.chain, trusted_release.load_chain(repository(), self.release)):
            self.assertEqual([entry.manifest.release_id for entry in chain], [f"r{number:04d}" for number in range(1, 197)])
            self.assertEqual([(entry.manifest.release_id, entry.commit) for entry in chain[-2:]],
                             [("r0195", R0195), ("r0196", self.release)])
        self.assertEqual((installed_release_id(self.release), installed_release_id(R0195)), ("r0196", "r0195"))
        for commit in REVIEWED:
            self.assertIsNone(installed_release_id(commit), commit)
        self.assertEqual(changes(R0195, self.release, "deploy/releases", "deploy/migration_authorizations", "deploy/updater_attestations"),
                         {f"A {MANIFEST}"})

    def test_manifest_declares_one_restart_and_two_additive_migrations(self):
        manifest = application_manifest.validate_manifest_dict(self.manifest, source_label=MANIFEST)
        self.assertEqual((manifest.release_id, manifest.previous_release_id, manifest.minimum_updater_protocol_version),
                         ("r0196", "r0195", 5))
        self.assertEqual(self.manifest["minimum_supported_release_id"], "r0195")
        self.assertEqual((tuple(manifest.migrations_required), manifest.migration_compatibility), (MIGRATIONS, "additive"))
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
            manifest, self.release, ROOT, planner.app_label_paths_for_checkout(ROOT), R0195,
        )), [])

    def test_trusted_plan_restarts_gunicorn_only_and_needs_no_manual_step(self):
        plans = [trusted_release.derive_plan(repo, self.release, R0195, "r0196", known_units=self.units) for repo in (self.repo, repository())]
        plan = plans[0]
        self.assertEqual(plan, plans[1])
        self.assertEqual((plan.installed_release_id, plan.installed_commit, plan.target_commit, plan.releases_in_plan),
                         ("r0195", R0195, self.release, ("r0196",)))
        self.assertEqual(plan.services_requiring_restart, RESTARTS)
        self.assertFalse(plan_restarts_engine(plan))
        self.assertEqual((tuple(plan.migrations_required), plan.migration_compatibility), (MIGRATIONS, "additive"))
        self.assertEqual(trusted_release.manual_blockers(plan, known_units=self.units), ())
        for field in (*base.EMPTY_FIELDS, *base.FALSE_FIELDS, "protected_runtime", "protected_runtime_transition"):
            self.assertFalse(getattr(plan, field), field)

    def test_the_companion_authorizes_exactly_two_columns_with_a_default(self):
        operations = MigrationLoader(None, ignore_no_migrations=True).disk_migrations[tuple(MIGRATIONS[0].split(".", 1))].operations
        self.assertEqual(hashlib.sha256(raw(self.release, "library/migrations/0122_waveform_refresh.py")).hexdigest(), MIGRATION_SHA256)
        self.assertEqual([(operations[index].name, operations[index].field.db_default) for index, _, _ in MANUAL], [("kind", "check"), ("refresh_only", False)])
        self.assertTrue(operations[2].field.null)
        tip = introducing(COMPANION)
        if tip is None:
            self.skipTest("C is created only after R is immutable")
        self.assertEqual(git("rev-list", "--parents", "-n", "1", tip).split(), [tip, self.release])
        self.assertEqual(changes(self.release, tip), {f"A {COMPANION}"})
        text = raw(tip, COMPANION).decode()
        record = migration_authorization.parse_companion(text.encode())
        self.assertEqual(text, json.dumps(record, indent=2) + "\n")
        self.assertEqual((record["release_id"], record["target_commit"], record["manifest_sha256"]),
                         ("r0196", self.release, hashlib.sha256(self.raw.encode()).hexdigest()))
        self.assertEqual(frozenset(migration_authorization.validate_release_companion(
            ROOT, tip, release_id="r0196", release_commit=self.release, migrations_required=MIGRATIONS)), IDENTITIES)
        plan = trusted_release.derive_plan(self.repo, tip, R0195, "r0196", known_units=self.units)
        # The station installs R, not the companion at the tip, and the companion does not change the fingerprint.
        self.assertEqual((plan.target_commit, plan.fingerprint),
                         (self.release, trusted_release.derive_plan(self.repo, self.release, R0195, "r0196", known_units=self.units).fingerprint))
        self.assertEqual(load_plan_authorizations(self.repo, tip, plan), {"r0196": IDENTITIES})
        self.assertEqual(load_plan_authorizations(self.repo, self.release, plan), {})

    def test_an_older_station_is_told_to_install_r0195_first(self):
        with self.assertRaises(trusted_release.ReleaseError):
            trusted_release.derive_plan(self.repo, self.release, previous.R0194, "r0196", known_units=self.units)

    def test_protected_updater_units_static_and_dependencies_are_unchanged(self):
        """Generation 17 stays, so the recovery payload stays current."""
        for path in ("deploy/updater_runtime", "deploy/updater_attestations", "deploy/updater_bootstrap"):
            self.assertEqual(git("rev-parse", f"{self.release}:{path}"), git("rev-parse", f"{R0195}:{path}"), path)
        self.assertEqual(changes(R0195, self.release, "static", "deploy/*.service", "deploy/*.timer", "deploy/*.path", "deploy/*.conf",
                                 ":(glob)**/static/**", ":(glob)**/requirements*.txt"), set())
        self.assertEqual(changes(R0195, self.release, ":(glob)**/migrations/**"), {f"A library/migrations/{ref.split('.')[1]}.py" for ref in MIGRATIONS})

    def test_the_playout_the_streams_and_the_diagnostic_instruments_are_those_of_r0195(self):
        """None of the services that keep running needs the new code: only the model definitions they load gained columns with defaults."""
        for path in ("library/services/engine.py", "encoders", "aircheck", "monitoring", "hardware", "rbds", "weather", "active_messages", "spoken", "production",
                     "library/services/audio_gap_history.py", "library/services/audio_gap_events.py", "library/management/commands/collect_audio_gap.py"):
            self.assertEqual(git("rev-parse", f"{self.release}:{path}"), git("rev-parse", f"{R0195}:{path}"), path)

    def test_replaced_audio_needs_its_analysis_and_an_acceptance_and_analyses_need_the_lock(self):
        for path, texts in {
            "library/services/media_review.py": ("if owed := analysis_owed(track, witness):", "if _unapproved(track, current(track_id), witness):"),
            "library/services/media_import.py": ("OTHER = (REPLACED, LEFT)", "    analyzer_admission.require()\n", "analyze=how in OTHER and not analyzed)"),
            "library/services/media_analysis.py": ("    analyzer_admission.require()\n",),
        }.items():
            for text in texts:
                self.assertIn(text, self.blob(path), path)

    def test_release_documents_carry_the_contract(self):
        notes = " ".join(self.blob(NOTES).replace("**", "").replace("> ", "").split())
        for text in (R0195, *MIGRATIONS, "The audio engine and the encoders keep running", "The recovery payload stays current", "Nobody stops or starts them",
                     "Replaced audio must be approved again", "Do not import a re-encoded library, or a large part of one, in one go", "`--dry-run` does not announce it",
                     "proven identical", "proven different", "listed as uncertain", "clearly another length", "stays in the hours that are already built",
                     "A new file path entered in Admin gives a warning only", "No cue point, lock, approval, Ready to Air, hold, detail or audio file changes",
                     "proven equal sample for sample", "Recovery is forward only", "retirement of the legacy analyzer", "Bidirectional Metadata Synchronization",
                     "Tiers 2 and 3", "roadmap 1.24", "The investigation of audio gaps is deferred",
                     COMPANION, "the tip of `main` is one commit ahead"):
            self.assertIn(text, notes, text)
        for station, path in GUIDES.items():
            with self.subTest(station=station):
                text_of = self.blob(path)
                guide = " ".join(text_of.replace("**", "").replace("> ", "").split())
                for text in (R0195, f"This guide is for {station} only", "needs its own authorization", "Without all four, stop", "The tip of `main` is the migration authorization",
                             "The audio engine and the encoders are not restarted", "Do not stop the analyzer or the backup timer", "No upload is in progress",
                             "Without a successful backup, stop", "the recovery payload is not refreshed", "Only Gunicorn has a new `MainPID`",
                             "Those of the engine and of the encoders are unchanged", "back by themselves", "Replaced audio must be approved again",
                             "Never import a re-encoded library, or a large part of one, in one go", "No refresh of the whole Library is part of the acceptance",
                             "Cue points were not changed", "must print nothing", "it is not Ready to Air", "The guarded conversion", "the nightly backup",
                             "Do not run `import_songs` on existing Tracks", "Never delete `analyzer.hold`", "Updates go forward only"):
                    self.assertIn(text, guide, text)
                self.assertEqual("mechanical disk" in guide, station == "WRJE")
                self.assertNotRegex(text_of, r"systemctl (stop|start|restart|mask|disable) isadoraair-(analyze|backup|engine|encoders)")
                order = [text_of.index(text) for text in (
                    "Never import a re-encoded", "## 1. Before", "tee ~/r0196-services-before.txt", "tee ~/r0196-units-before.txt", "## 2. Install", "## 3. Verify the update",
                    "sha256sum /opt/isadoraair/deploy/releases/r0196.json", "showmigrations library", "tee ~/r0196-services-after.txt",
                    "tee ~/r0196-units-after.txt", "## 4. A scan", "**Run reconciliation**", "## 5. Refresh Waveform", "> ~/r0196-tracks-before.txt",
                    "**Refresh the selected waveforms**", "> ~/r0196-tracks-after.txt", "## 6. An unregistered file", "**Import Track…**", "## 7. Uploads",
                    "~/r0196-test.wav", "## 8. Station acceptance", "## 9. If something does not work")]
                self.assertEqual(order, sorted(order))
                for block in re.findall(r"```bash\n(.*?)```", text_of, re.S):
                    subprocess.run(["bash", "-n"], input=block, text=True, check=True)

    def test_what_the_guides_look_for_is_what_the_pages_say(self):
        for path, texts in {
            "library/templates/library/reconciliation.html": ("Files and duplicates", "Run reconciliation", "Media review", "Integrity evidence", "Files at most",
                                                              "Minutes at most", "Refresh the selected waveforms", "Import Track…", "Unregistered file",
                                                              "Your sign-in has expired.", "Sign in again"),
            "library/templates/library/_integrity_evidence.html": ("'Pause'", "'Continue'", "`Cancel ${what}`", "Waiting: an update holds the analyzer."),
            "library/templates/library/_media_review.html": ("Analyze this file now", "Accept as-is…"),
            "library/templates/library/track_detail.html": ("Refresh Waveform", "'Waveform refreshed '", "Cue points were not changed."),
            "library/services/integrity_evidence.py": ("Older waveform",),
            "library/services/media_review.py": ("holds other audio than this Track had",),
            "library/models.py": ('"Library Reconciliation"',),
        }.items():
            for text in texts:
                self.assertIn(text, self.blob(path), path)


class R0196GuideCommandTests(TestCase):
    def test_the_read_only_program_of_the_guides_runs_and_notices_a_change(self):
        kind, _ = CategoryKind.objects.get_or_create(code="music", defaults={"name": "Music"})
        category = Category.objects.create(code="Example", name="Example", kind=kind)
        track = Track.objects.create(title="1", artist=Artist.objects.create(name="Example"), category=category, filepath="/nonexistent/1.flac")
        for path in GUIDES.values():
            programs = re.findall(r"manage\.py shell -v 0 -c '([^']*)'", git("show", f"{release_identity()}:{path}"))
            self.assertEqual((len(programs), len(set(programs))), (2, 1), path)

            def said():
                out = io.StringIO()
                with contextlib.redirect_stdout(out), patch.dict(os.environ, TRACKS=str(track.pk)):
                    exec(compile(programs[0], path, "exec"), {})
                return out.getvalue()
            before = said()
            self.assertIn("Tracks: 1\n", before)
            self.assertIn(f"{track.pk} ready False | decisions", before)
            Track.objects.filter(pk=track.pk).update(play_count=F("play_count") + 1)            # what playing does is no difference
            self.assertEqual(said(), before)
            for changed in ("outro_starts_seconds = coalesce(outro_starts_seconds, 0) + 1", "ready2air = NOT ready2air", "cue_marker_state = cue_marker_state || jsonb_build_object(random()::text, 1)",
                            "title = title || 'x'"):
                with connection.cursor() as cursor:                                             # past the guard of the cue points
                    cursor.execute(f"UPDATE library_track SET {changed} WHERE id = %s", [track.pk])
                self.assertNotEqual(said(), before, changed)
                before = said()
            Track.objects.filter(pk=track.pk).update(ready2air=False)


class R0196MigrationContractTests(TransactionTestCase):
    def test_protected_probe_classifies_applies_and_keeps_what_is_recorded(self):
        release = release_identity()
        repo = repository()
        units = trusted_release.resolve_known_managed_units(active_policy=active_policy())
        plan = trusted_release.derive_plan(repo, release, R0195, "r0196", known_units=units)
        executor = MigrationExecutor(connection)
        leaves = executor.loader.graph.leaf_nodes()
        nodes = {tuple(ref.split(".", 1)) for ref in MIGRATIONS}
        baseline = sorted(set(leaves) - {*nodes, *LATER_MIGRATIONS} | {("library", "0121_integrity_census")})
        try:
            executor.migrate(baseline)
            apps = executor.loader.project_state(baseline).apps
            kind, _ = apps.get_model("library", "CategoryKind").objects.get_or_create(code="music", defaults={"name": "Music"})
            category = apps.get_model("library", "Category").objects.create(code="Example", name="Example", kind=kind)
            artist = apps.get_model("library", "Artist").objects.create(name="Example")
            tracks, jobs, censuses, uploads = [apps.get_model("library", name).objects for name in (
                "Track", "TrackAnalysisJob", "IntegrityCensus", "UploadSession")]
            now = timezone.now()
            track = tracks.create(title="1", artist=artist, category=category, filepath="/nonexistent/1.flac", ready2air=True, cue_in_seconds=1.5)
            jobs.create(track=track, state="completed", origin="import", requested_at=now, finished_at=now)

            def recorded():
                return [list(model.order_by("pk").values()) for model in (tracks, jobs, censuses, uploads)]
            before = recorded()
            raw_probe = build_probe_payload(release_id="r0196", target_commit=release)
            probe = _strict_probe(json.dumps(raw_probe).encode(), review_context=True)
            self.assertEqual(probe["manifest_sha256"], hashlib.sha256((ROOT / MANIFEST).read_bytes()).hexdigest())
            # The probe describes the whole checkout, which may be newer than r0196.
            self.assertEqual(sorted(entry["ref"] for entry in probe["plan"]), sorted((*MIGRATIONS, *LATER_REFS)))
            probe = dict(probe, plan=[entry for entry in probe["plan"] if entry["ref"] in MIGRATIONS],
                         nodes={ref: parents for ref, parents in probe["nodes"].items() if ref not in LATER_REFS},
                         manual_operations=[entry for entry in probe["manual_operations"] if entry["ref"] not in LATER_REFS])
            self.assertEqual([[(entry["operation"], entry["classification"]) for entry in migration["operations"]] for migration in probe["plan"]],
                             [[("AddField", "manual"), ("AddField", "manual"), ("AddField", "additive")], [("AlterField", "additive")]])
            self.assertEqual([(entry["ref"], entry["operation_index"], entry["operation"]) for entry in probe["manual_operations"]],
                             [(MIGRATIONS[0], index, operation) for index, operation, _ in MANUAL])
            self.assertEqual(probe["conflicts"], {})
            current = {"nodes": {ref: parents for ref, parents in probe["nodes"].items() if ref not in MIGRATIONS}}
            verifier = Executor.__new__(Executor)
            verifier.repository = repo
            verifier.store, verifier.approval_store = Mock(), Mock()
            verifier.approval_store.find.return_value = None

            def validate(trusted):
                return list(verifier._validate_target_schema(plan, probe, current, "r0196-fixture",
                                                             migration_already_started=False, trusted_tip=trusted))
            with self.assertRaises(ExecutionError) as refused:                  # without C the update would stop before any change
                validate(release)
            self.assertEqual(refused.exception.classification, "MIGRATION_OPERATION_MANUAL")
            verifier.approval_store.reset_mock()
            if tip := introducing(COMPANION):
                self.assertEqual(validate(tip), list(MIGRATIONS))
                self.assertEqual(verifier.last_authorization_source, "central")
                verifier.approval_store.find.assert_not_called()

            MigrationExecutor(connection).migrate(leaves)
            # Nothing recorded changed, and what exists is a complete analysis and nothing else.
            self.assertEqual(recorded(), before)
            with connection.cursor() as cursor:
                cursor.execute("SELECT refresh_only, outstanding FROM library_trackanalysisjob")
                self.assertEqual(cursor.fetchall(), [(False, None)])
            # A service still running r0195 goes on reading, adding and deleting rows without the new columns.
            other = tracks.create(title="2", artist=artist, category=category, filepath="/nonexistent/2.flac")
            jobs.create(track=other, state="pending", origin="import", requested_at=now)
            censuses.create(created_at=now, updated_at=now)
            with connection.cursor() as cursor:
                cursor.execute("SELECT kind FROM library_integritycensus")
                self.assertEqual(cursor.fetchall(), [("check",)])
            censuses.all().delete()
            jobs.all().delete()
            tracks.all().delete()
            final = build_probe_payload(release_id="r0196", target_commit=release)
            self.assertEqual((final["plan"], final["applied"]), ([], sorted(probe["applied"] + [*MIGRATIONS, *LATER_REFS])))
        finally:
            MigrationExecutor(connection).migrate(leaves)
