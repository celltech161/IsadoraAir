"""Immutable r0198 release contract: rotation weights that count, optional promotion of new music, and the Library's weight and date, from r0197.

One release commit on the accepted candidate. The migration is additive for the updater itself, so there is no authorization commit."""

import contextlib
import hashlib
import io
import json
import re
import subprocess
from datetime import datetime, timedelta
from unittest.mock import Mock, patch

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import SimpleTestCase, TransactionTestCase
from django.utils import timezone

from . import test_r0197_release as previous
from .test_r0167_release import active_policy
from isadoraair_updater import release as trusted_release
from isadoraair_updater.chain import SinglePassRepository
from isadoraair_updater.executor import Executor, _strict_probe
from isadoraair_updater.migration_authorization import load_plan_authorizations
from isadoraair_updater.process import CommandRunner

from library.models import NewMusicTrack, RotationPolicy, Track
from library.services.engine_restart_safety import plan_restarts_engine
from library.tests import test_rotation_pages as pages
from monitoring.services.release_status import installed_release_id
from updatecenter import cross_check, manifest as application_manifest, planner
from updatecenter.management.commands.updatecenter_probe import build_probe_payload


ROOT, git, repository, base = previous.ROOT, previous.git, previous.repository, previous.base
raw, changes, introducing = previous.raw, previous.changes, previous.introducing
# The r0197 release commit, which the stations run and which is the published main.
R0197 = "0d31ca65de570d09bd293d9f39b4279049383d7e"
R0197_TREE = "9741f3fc67f94b815ba324fdb22d44c7df1f1862"
# The engineering commits, newest first. The first, the direct parent, is the accepted candidate.
REVIEWED = ("b30d86cbfb3c24f537b64b7ccad59adc206dd17c",
            "a461977d5369338cfe480dda8a6361b82bebad29",
            "3d9054f73e9d3f0055cd8721e7974521e38d3f2d",
            "e22f132ef95e113f8cde331fb879c1f2dc7159b0",
            "389ec195f597b8b8352eb133d87ebba63b87fb45",
            "8591031ab10fc0f5e5df6818065919f09a7c256c",
            "e33f1af9e76e60fab5f693c8209d3998ee3b443c",
            "539ee3058e18f7637bf59c90b2effb8b946ebd73",
            "9d042fbc7201ba29510c3412209b9f1122cb3200",
            "dbc45211677b0b586f3644e54f7ebb3494c40fd5",
            "c8b423349e8cdbbfadcccd00e80a66181e9aefe5",
            "0129a8768ea5dd3d46f90830e4d1731a46b34f5d",
            "abc4e60372d66a534f38162718e81b7e91358280")
ACCEPTED_TREE = "c57578fc10c156ea4a981d86d0fe60990de5f1c7"
MIGRATION = "library.0126_rotation_policy_new_music"
MIGRATION_SHA256 = "327743345f68629459b3bb28cb90353577114ce4e3074c01c4dc8b86e983d88e"
MANIFEST = "deploy/releases/r0198.json"
COMPANION = "deploy/migration_authorizations/r0198.json"
NOTES = "docs/releases/r0198.md"
GUIDES = {station: f"docs/releases/r0198_installation_{station.lower()}.md" for station in ("KOGR", "WRJE")}
RELEASE_FILES = {MANIFEST, NOTES, *GUIDES.values(), "updatecenter/tests/test_r0198_release.py"}
#: Every file outside documentation and tests that differs from r0197.
PRODUCT = {
    "A library/migrations/0126_rotation_policy_new_music.py",
    "A library/services/category_health.py",
    "A library/services/new_music.py",
    "A library/services/new_music_report.py",
    "A library/services/rotation_policy.py",
    "A library/templates/admin/library/rotationpolicy/change_form.html",
    "A library/templates/library/_report_pages.html",
    "A library/templates/library/category_health.html",
    "A library/templates/library/new_music.html",
    "A library/views_rotation.py",
    "M library/admin.py",
    "M library/apps.py",
    "M library/models.py",
    "M library/services/flac_conversion.py",
    "M library/services/log_builder.py",
    "M library/services/track_bulk_edit.py",
    "M library/services/track_filters.py",
    "M library/services/track_split.py",
    "M library/templates/library/library.html",
    "M library/templates/library/reports.html",
    "M library/templates/library/upload_history.html",
    "M library/urls.py",
    "M library/views.py",
}
RESTARTS = ("isadoraair-gunicorn", "isadoraair-engine")
# Migrations introduced by later releases. They are not part of r0198's contract and are not applied at its baseline.
LATER_MIGRATIONS = (("library", "0127_default_weight_two"), ("library", "0128_logitem_new_music_selection"),
                    ("library", "0129_hybrid_promotion"))
LATER_REFS = tuple(f"{app}.{name}" for app, name in LATER_MIGRATIONS)


def release_identity():
    commit = introducing(MANIFEST)
    assert commit, "r0198 has not been committed"
    return commit


class R0198ReleaseContractTests(SimpleTestCase):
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

    def test_history_is_linear_from_r0197_through_the_reviewed_commits(self):
        self.assertEqual(git("rev-parse", f"{R0197}^{{tree}}"), R0197_TREE)
        self.assertEqual(git("rev-parse", f"{REVIEWED[0]}^{{tree}}"), ACCEPTED_TREE)
        line = [self.release, *REVIEWED, R0197]
        self.assertEqual(git("rev-list", "--parents", f"{R0197}..{self.release}").splitlines(),
                         [f"{commit} {parent}" for commit, parent in zip(line, line[1:])])      # no merges: GitHub rule on main

    def test_the_release_is_the_reviewed_product_and_five_files(self):
        self.assertEqual(changes(REVIEWED[0], self.release), {f"A {path}" for path in RELEASE_FILES})
        self.assertEqual(changes(R0197, self.release, ".", ":!docs", ":!*.md", ":(exclude,glob)**/tests/**", f":!{MANIFEST}"), PRODUCT)

    def test_chain_identifies_r0198_only_at_introduction(self):
        for chain in (self.chain, trusted_release.load_chain(repository(), self.release)):
            self.assertEqual([entry.manifest.release_id for entry in chain], [f"r{number:04d}" for number in range(1, 199)])
            self.assertEqual([(entry.manifest.release_id, entry.commit) for entry in chain[-2:]],
                             [("r0197", R0197), ("r0198", self.release)])
        self.assertEqual((installed_release_id(self.release), installed_release_id(R0197)), ("r0198", "r0197"))
        for commit in REVIEWED:
            self.assertIsNone(installed_release_id(commit), commit)
        self.assertEqual(changes(R0197, self.release, "deploy/releases", "deploy/migration_authorizations", "deploy/updater_attestations"),
                         {f"A {MANIFEST}"})

    def test_manifest_declares_two_restarts_and_one_additive_migration(self):
        manifest = application_manifest.validate_manifest_dict(self.manifest, source_label=MANIFEST)
        self.assertEqual((manifest.release_id, manifest.previous_release_id, manifest.minimum_updater_protocol_version),
                         ("r0198", "r0197", 5))
        self.assertEqual(self.manifest["minimum_supported_release_id"], "r0197")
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
            manifest, self.release, ROOT, planner.app_label_paths_for_checkout(ROOT), R0197,
        )), [])

    def test_trusted_plan_restarts_gunicorn_and_the_engine_and_needs_no_manual_step(self):
        plans = [trusted_release.derive_plan(repo, self.release, R0197, "r0198", known_units=self.units) for repo in (self.repo, repository())]
        plan = plans[0]
        self.assertEqual(plan, plans[1])
        self.assertEqual((plan.installed_release_id, plan.installed_commit, plan.target_commit, plan.releases_in_plan),
                         ("r0197", R0197, self.release, ("r0198",)))
        self.assertEqual(plan.services_requiring_restart, RESTARTS)
        self.assertTrue(plan_restarts_engine(plan))
        self.assertEqual((tuple(plan.migrations_required), plan.migration_compatibility), ((MIGRATION,), "additive"))
        self.assertEqual(trusted_release.manual_blockers(plan, known_units=self.units), ())
        for field in (*base.EMPTY_FIELDS, *base.FALSE_FIELDS, "protected_runtime", "protected_runtime_transition"):
            self.assertFalse(getattr(plan, field), field)

    def test_no_migration_authorization_exists_or_is_needed(self):
        self.assertIsNone(introducing(COMPANION))
        self.assertEqual(hashlib.sha256(raw(self.release, f"library/migrations/{MIGRATION.split('.')[1]}.py")).hexdigest(), MIGRATION_SHA256)
        plan = trusted_release.derive_plan(self.repo, self.release, R0197, "r0198", known_units=self.units)
        self.assertEqual(load_plan_authorizations(self.repo, self.release, plan), {})

    def test_an_older_station_is_told_to_install_r0197_first(self):
        with self.assertRaises(trusted_release.ReleaseError):
            trusted_release.derive_plan(self.repo, self.release, previous.R0196, "r0198", known_units=self.units)

    def test_protected_updater_units_static_and_dependencies_are_unchanged(self):
        """Generation 17 stays, so the recovery payload stays current."""
        for path in ("deploy/updater_runtime", "deploy/updater_attestations", "deploy/updater_bootstrap"):
            self.assertEqual(git("rev-parse", f"{self.release}:{path}"), git("rev-parse", f"{R0197}:{path}"), path)
        self.assertEqual(changes(R0197, self.release, "static", "deploy/*.service", "deploy/*.timer", "deploy/*.path", "deploy/*.conf",
                                 ":(glob)**/static/**", ":(glob)**/requirements*.txt"), set())
        self.assertEqual(changes(R0197, self.release, ":(glob)**/migrations/**"), {f"A library/migrations/{MIGRATION.split('.')[1]}.py"})

    def test_what_the_services_that_keep_running_use_is_that_of_r0197(self):
        """The engine's own module is the same, too: it restarts for the scheduler that it loads."""
        for path in ("library/services/engine.py", "encoders", "aircheck", "monitoring", "hardware", "rbds", "active_messages", "spoken", "production", "weather",
                     "webrequests", "isadoraair"):
            self.assertEqual(git("rev-parse", f"{self.release}:{path}"), git("rev-parse", f"{R0197}:{path}"), path)
        self.assertIn("log_builder", self.blob("library/services/engine.py"))

    def test_release_documents_carry_the_contract(self):
        flat = lambda path: " ".join(self.blob(path).replace("**", "").replace("> ", "").split())      # noqa: E731
        notes = flat(NOTES)
        for text in (R0197, MIGRATION, "The program stops for some seconds", "The encoders are not restarted", "The recovery payload stays current", "Nobody stops or starts them",
                     "No migration authorization is needed", "0.25, 0.5, 1, 1.5, 3 and 6", "Promotion is off until an operator switches it on",
                     "Nothing that is in the Library at the installation is new", "No Track's own weight changes", "also for jingles and spoken items",
                     "recognized by artist and title alone", "Targets are a best effort", "Audio-gap diagnostics must stay off", "Recovery is forward only", "r0199", "ISRC", "ALSA mixer",
                     "warnings about hour logs", "bitrate", "2.8"):
            self.assertIn(text, notes, text)
        for station, path in GUIDES.items():
            with self.subTest(station=station):
                text_of, guide = self.blob(path), flat(path)
                for text in (R0197, f"This guide is for {station} only", "needs its own authorization", "Without all four, stop", "The audio engine restarts", "The encoders are not restarted",
                             "Do not stop the analyzer or the backup timer", "No upload is in progress", "Without a successful backup, stop", "the recovery payload is not refreshed",
                             "do not override it", "Only Gunicorn and the engine have a new `MainPID`", "Those of the encoders are unchanged", "back by themselves", "The audio-gap diagnostics are off",
                             "Weights and Ready to Air are unchanged", "must print nothing", "0.25, 0.5, 1, 1.5, 3 and 6", "Promotion is Off", "Load the weighting from before r0198",
                             "Do not press it for a test", "a small group that you choose", "also while promotion is off", "Nobody has to switch it on", "their former weight",
                             "`0 of 3`", "the nightly backup", "Keep the diagnostics off afterwards", "Never delete `analyzer.hold`", "Updates go forward only"):
                    self.assertIn(text, guide, text)
                self.assertEqual("mechanical disk" in guide, station == "WRJE")
                self.assertNotRegex(text_of, r"systemctl (stop|start|restart|mask|disable) isadoraair-(analyze|backup|encoders)")
                order = [text_of.index(text) for text in (
                    "## 1. Before", "**The audio-gap diagnostics are off.**", "tee ~/r0198-services-before.txt", "tee ~/r0198-units-before.txt", "> ~/r0198-tracks-before.txt", "## 2. Install",
                    "## 3. Verify the update", "sha256sum /opt/isadoraair/deploy/releases/r0198.json", "showmigrations library", "tee ~/r0198-services-after.txt",
                    "tee ~/r0198-units-after.txt", "> ~/r0198-tracks-after.txt", "## 4. The settings", "## 5. The Library", "## 6. New music", "## 7. The hours that are built",
                    "## 8. Promotion: your decision", "## 9. Station acceptance", "## 10. If something does not work")]
                self.assertEqual(order, sorted(order))
                for block in re.findall(r"```bash\n(.*?)```", text_of, re.S):
                    subprocess.run(["bash", "-n"], input=block, text=True, check=True)
                for target in re.findall(r"\]\(([^)#]+)", text_of):
                    self.assertTrue((ROOT / path).parent.joinpath(target).is_file(), target)

    def test_what_the_guides_look_for_is_what_the_pages_say(self):
        for path, texts in {
            "library/templates/library/library.html": (">Wt <", ">Added <", "<legend>Weight</legend>", "<legend>Added</legend>", ">Ready to air</option>", ">Set weight…</option>",
                                                       ">Promote as new…</button>", "are new music from now."),
            "library/templates/library/new_music.html": ("Promotion is switched off", "made new by an operator", "New since", "Preferred now in", "'End promotion'"),
            "library/services/new_music_report.py": ("Awaiting its debut", "New music has its share of"),
            "library/templates/admin/library/rotationpolicy/change_form.html": (">Load the defaults (0.25 to 6)</button>", ">Load the weighting from before r0198</button>"),
            "library/admin.py": ("Category exceptions",),
            "hardware/models.py": ("Enable audio-gap diagnostics",),
        }.items():
            for text in texts:
                self.assertIn(text, self.blob(path), path)


class R0198GuideWalkTests(pages.Pages):
    """What the guides promise, on the pages themselves."""

    def test_the_read_only_program_of_the_guides_runs_and_notices_a_change(self):
        track = self.track(title="1", rotation_weight=3)
        for path in GUIDES.values():
            programs = re.findall(r"manage\.py shell -v 0 -c '([^']*)'", git("show", f"{release_identity()}:{path}"))
            self.assertEqual((len(programs), len(set(programs))), (2, 1), path)

            def said():
                out, count = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(count):
                    exec(compile(programs[0], path, "exec"), {})
                return out.getvalue(), count.getvalue()
            before, counts = said()
            self.assertIn(f"{track.pk} ready True weight 3\n", before)
            self.assertEqual(len(before.splitlines()), Track.objects.count())
            self.assertRegex(counts, r"(?m)^weight 3 Tracks [1-9]\d* Ready to Air [1-9]\d*$")
            for field, value in (("rotation_weight", 4), ("ready2air", False)):
                Track.objects.filter(pk=track.pk).update(**{field: value})
                self.assertNotEqual(said()[0], before, field)
                Track.objects.filter(pk=track.pk).update(rotation_weight=3, ready2air=True)
            self.assertEqual(said()[0], before)

    def test_settings_and_enrollment_as_the_guides_say(self):
        policy = RotationPolicy.ensure()
        self.assertEqual(policy.multipliers, (0.25, 0.5, 1.0, 1.5, 3.0, 6.0))
        self.assertEqual((policy.never_played_factor, policy.dormant_factor, policy.new_music_factor, policy.promotion, policy.window_days, policy.target_spins,
                          policy.target_days, policy.debut_days, policy.max_share, policy.categories.count()), (3, 2, 6, "disabled", 30, 3, 30, 7, 20, 0))
        page = self.client.get(f"/admin/library/rotationpolicy/{policy.pk}/change/").content.decode()
        for text in ("Load the weighting from before r0198", "New for (days)", "Target plays", "Target period (days)", "First play within (days)", "Largest share for new music (%)", "Long dormant",
                     "Category exceptions"):
            self.assertIn(text, page)
        track = self.track(title="Older", rotation_weight=3)
        Track.objects.filter(pk=track.pk).update(created_at=timezone.now() - timedelta(days=40))
        self.assertEqual(self.post("/api/tracks/new-music/", action="enroll", ids=[track.pk]).json()["changed"], 1)
        report = self.get("/api/reports/new-music/")
        row = next(item for item in report["items"] if item["id"] == track.pk)
        self.assertEqual((report["mode"], row["origin"], row["spins"], row["target"], row["upcoming"], row["state_name"], row["preferred_in"], row["category"]),
                         ("disabled", "enrolled", 0, 3, 0, "Awaiting its debut", [], track.category.name))
        self.assertEqual(timezone.localdate(datetime.fromisoformat(row["approved"])), timezone.localdate())
        self.assertLess(datetime.fromisoformat(row["added"]), timezone.now() - timedelta(days=39))


class R0198MigrationContractTests(TransactionTestCase):
    def test_protected_probe_accepts_applies_and_keeps_what_is_recorded(self):
        release = release_identity()
        repo = repository()
        units = trusted_release.resolve_known_managed_units(active_policy=active_policy())
        plan = trusted_release.derive_plan(repo, release, R0197, "r0198", known_units=units)
        executor = MigrationExecutor(connection)
        leaves = executor.loader.graph.leaf_nodes()
        node = tuple(MIGRATION.split(".", 1))
        baseline = sorted(set(leaves) - {node, *LATER_MIGRATIONS} | {("library", "0125_deleted_track_file")})
        try:
            executor.migrate(baseline)
            apps = executor.loader.project_state(baseline).apps
            kind, _ = apps.get_model("library", "CategoryKind").objects.get_or_create(code="music", defaults={"name": "Music"})
            category = apps.get_model("library", "Category").objects.create(code="Example", name="Example", kind=kind)
            artist = apps.get_model("library", "Artist").objects.create(name="Example")
            tracks, categories = [apps.get_model("library", name).objects for name in ("Track", "Category")]
            for number in range(6):
                tracks.create(title=str(number), artist=artist, category=category, filepath=f"/nonexistent/{number}.flac", ready2air=number % 2 == 0, rotation_weight=number)

            def recorded():
                return [list(model.order_by("pk").values()) for model in (tracks, categories)]
            before = recorded()
            raw_probe = build_probe_payload(release_id="r0198", target_commit=release)
            probe = _strict_probe(json.dumps(raw_probe).encode(), review_context=True)
            self.assertEqual(probe["manifest_sha256"], hashlib.sha256((ROOT / MANIFEST).read_bytes()).hexdigest())
            # The probe describes the whole checkout, which may be newer than r0198.
            self.assertEqual(sorted(entry["ref"] for entry in probe["plan"]), sorted((MIGRATION, *LATER_REFS)))
            probe = dict(probe, plan=[entry for entry in probe["plan"] if entry["ref"] == MIGRATION],
                         nodes={ref: parents for ref, parents in probe["nodes"].items() if ref not in LATER_REFS},
                         manual_operations=[entry for entry in probe["manual_operations"] if entry["ref"] not in LATER_REFS])
            self.assertEqual([(entry["operation"], entry["classification"]) for entry in probe["plan"][0]["operations"]],
                             [("CreateModel", "additive"), ("AlterField", "additive"), ("CreateModel", "additive"), ("CreateModel", "additive")])
            self.assertEqual((probe["manual_operations"], probe["conflicts"]), ([], {}))
            current = {"nodes": {ref: parents for ref, parents in probe["nodes"].items() if ref != MIGRATION}}
            verifier = Executor.__new__(Executor)
            verifier.repository = repo
            verifier.store, verifier.approval_store = Mock(), Mock()
            verifier.approval_store.find.return_value = None
            # Without any authorization and without an operator's approval.
            self.assertEqual(list(verifier._validate_target_schema(plan, probe, current, "r0198-fixture", migration_already_started=False, trusted_tip=release)),
                             [MIGRATION])

            MigrationExecutor(connection).migrate(leaves)
            self.assertEqual(recorded(), before)
            self.assertFalse(NewMusicTrack.objects.exists())                # nothing in the Library is new
            # A service still running r0197 goes on reading, adding and deleting Tracks; it knows nothing of the new tables.
            tracks.create(title="other", artist=artist, category=category, filepath="/nonexistent/other.flac", ready2air=True)
            tracks.all().delete()
            final = build_probe_payload(release_id="r0198", target_commit=release)
            self.assertEqual((final["plan"], final["applied"]), ([], sorted(probe["applied"] + [MIGRATION, *LATER_REFS])))
        finally:
            MigrationExecutor(connection).migrate(leaves)
