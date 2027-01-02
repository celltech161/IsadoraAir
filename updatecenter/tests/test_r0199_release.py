"""Immutable r0199 release contract: six maintenance items, the weight and new-music choice in Coming Up, and Hybrid promotion, from r0198.

R is one release commit on the accepted candidate. C, its direct child, adds only the migration authorization."""

import contextlib
import copy
import hashlib
import io
import json
import re
import subprocess
from datetime import date
from unittest.mock import Mock

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.loader import MigrationLoader
from django.test import SimpleTestCase, TransactionTestCase
from django.utils import timezone

from . import test_r0198_release as previous
from .test_r0167_release import active_policy
from isadoraair_updater import release as trusted_release
from isadoraair_updater.chain import SinglePassRepository
from isadoraair_updater.executor import ExecutionError, Executor, _strict_probe
from isadoraair_updater.migration_authorization import central_authorization_covers, load_plan_authorizations
from isadoraair_updater.process import CommandRunner

from library.models import NewMusicTrack, RotationPolicy, Track
from library.services.engine_restart_safety import plan_restarts_engine
from library.tests import test_rotation_pages as pages
from monitoring.services.release_status import installed_release_id
from updatecenter import cross_check, manifest as application_manifest, migration_authorization, planner
from updatecenter.management.commands.updatecenter_probe import build_probe_payload


ROOT, git, repository, base = previous.ROOT, previous.git, previous.repository, previous.base
raw, changes, introducing = previous.raw, previous.changes, previous.introducing
# The r0198 release commit, which the stations run and which is the published main.
R0198 = "fec6808a1e87e203a87cc556d9eb4c382ae9168e"
R0198_TREE = "912c2970121d6c7a3c3ec8edf68cba226c7dd08e"
# The engineering commits, newest first. The first, the direct parent, is the accepted candidate.
REVIEWED = ("ac278060295b1b05370cac0c6a04d6889b5f04c2",
            "1b3951838f14bc51187e47f7329ea43b9fa9c275",
            "aed6f06c1648ebfc7dee588569dff616d1003e15",
            "84664a081c752730bc5d62af54f96283e4f0e656",
            "6fbdfb7eb654b81290ea57611ce58d4ac6bef278",
            "9ce20a10a24f580eb87c778620ea59ed64fb256b",
            "7716b831b7ce857a76d23908799034d27144a7ff",
            "1f1c7b78798357225cb5f985db95a441a98994dc",
            "d1a8f1e3df458be322fc98acfc28251e33ab4daf",
            "bb274768fee23aab6fc3c71287e99d839a825434",
            "aeecad49694282e737a9226c71b84c48f1a99634",
            "fc09f4bf720472fe4d9595521041bfd3b7643245",
            "a4bebdf7144b73eb8ce2f611cc3c426bccf2df9f",
            "be4cf0edde2e1e09fffbb96ef3e5b4634be790cd",
            "b649c811c590f886ee7dac8cd93567109d1cb686",
            "d3ed1387f53a5c97b8ebd5b57bdf9768787eb933",
            "3f55f7edc035baaf29bb34781587cdad733ae45a",
            "3d34cf0ada54c35ccc1f2081b50238140710bea3",
            "4815a0afc3331a639a7d5925df01bfd7efe7d50a",
            "3c98557b9a0e6c5752733cc5e2d2fe8796e6f141",
            "bebd7c1efe4f6e6903b0825136c30761fc563572")
ACCEPTED_TREE = "1c040aaee27888fc7f11a55435b1815f4272b5bd"
MIGRATIONS = {     # with the SHA-256 of each file
    "library.0127_default_weight_two": "8ceddf4707cbab09aa9c828c445e7930456c798cc8e65590724c012adfba3bbe",
    "library.0128_logitem_new_music_selection": "a2060fb2abf284d6138fafdf4f671101ea9a2704e04bb6e2281d49a3772126ac",
    "library.0129_hybrid_promotion": "5a57d95c350696cdb287a6e1e5e71a011cba0769b05ae05145d3bd480a4e3a11",
}
#: The one operation that the updater calls manual, and that C authorizes.
DEFAULT_WEIGHT = ("library.0127_default_weight_two", 2, "AlterField")
IDENTITY = (DEFAULT_WEIGHT[0], MIGRATIONS[DEFAULT_WEIGHT[0]], *DEFAULT_WEIGHT[1:], "manual")
MANIFEST = "deploy/releases/r0199.json"
COMPANION = "deploy/migration_authorizations/r0199.json"
NOTES = "docs/releases/r0199.md"
GUIDES = {station: f"docs/releases/r0199_installation_{station.lower()}.md" for station in ("KOGR", "WRJE")}
RELEASE_FILES = {MANIFEST, NOTES, *GUIDES.values(), "updatecenter/tests/test_r0199_release.py"}
#: Every file outside documentation and tests that differs from r0198.
PRODUCT = {
    "A library/migrations/0127_default_weight_two.py",
    "A library/migrations/0128_logitem_new_music_selection.py",
    "A library/migrations/0129_hybrid_promotion.py",
    "A library/services/bitrate.py",
    "A library/services/isrc.py",
    "A library/services/selection_warnings.py",
    "M encoders/services/encoder_manager.py",
    "M encoders/services/lkg.py",
    "M hardware/admin.py",
    "M hardware/devices.py",
    "M library/admin.py",
    "M library/management/commands/backfill_isrc.py",
    "M library/management/commands/backfill_isrc_musicbrainz.py",
    "M library/management/commands/cd_rip_run.py",
    "M library/management/commands/import_songs.py",
    "M library/management/commands/prep_mitd_show.py",
    "M library/management/commands/sync_track_file.py",
    "M library/models.py",
    "M library/services/category_health.py",
    "M library/services/engine.py",
    "M library/services/log_builder.py",
    "M library/services/media_import.py",
    "M library/services/media_remediation.py",
    "M library/services/new_music_report.py",
    "M library/services/queue_replace.py",
    "M library/services/rotation_policy.py",
    "M library/templates/library/_report_pages.html",
    "M library/templates/library/category_health.html",
    "M library/templates/library/dashboard.html",
    "M library/templates/library/new_music.html",
    "M library/templates/library/track_detail.html",
    "M library/views.py",
    "M library/views_rotation.py",
    "M monitoring/templates/monitoring/dashboard.html",
    "M monitoring/views.py",
    "M webrequests/services.py",
}
RESTARTS = ("isadoraair-gunicorn", "isadoraair-engine", "isadoraair-encoders")
# Migrations introduced by later releases. They are not part of r0199's contract and are not applied at its baseline.
LATER_MIGRATIONS = ()
LATER_REFS = tuple(f"{app}.{name}" for app, name in LATER_MIGRATIONS)


def release_identity():
    commit = introducing(MANIFEST)
    assert commit, "r0199 has not been committed"
    return commit


class R0199ReleaseContractTests(SimpleTestCase):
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

    def plan(self, tip=None, repo=None):
        return trusted_release.derive_plan(repo or self.repo, tip or self.release, R0198, "r0199", known_units=self.units)

    def test_history_is_linear_from_r0198_through_the_reviewed_commits(self):
        self.assertEqual(git("rev-parse", f"{R0198}^{{tree}}"), R0198_TREE)
        self.assertEqual(git("rev-parse", f"{REVIEWED[0]}^{{tree}}"), ACCEPTED_TREE)
        line = [self.release, *REVIEWED, R0198]
        self.assertEqual(git("rev-list", "--parents", f"{R0198}..{self.release}").splitlines(),
                         [f"{commit} {parent}" for commit, parent in zip(line, line[1:])])      # no merges: GitHub rule on main

    def test_the_release_is_the_reviewed_product_and_five_files(self):
        self.assertEqual(changes(REVIEWED[0], self.release), {f"A {path}" for path in RELEASE_FILES})
        self.assertEqual(changes(R0198, self.release, ".", ":!docs", ":!*.md", ":(exclude,glob)**/tests/**", f":!{MANIFEST}"), PRODUCT)

    def test_chain_identifies_r0199_only_at_introduction(self):
        for chain in (self.chain, trusted_release.load_chain(repository(), self.release)):
            self.assertEqual([entry.manifest.release_id for entry in chain], [f"r{number:04d}" for number in range(1, 200)])
            self.assertEqual([(entry.manifest.release_id, entry.commit) for entry in chain[-2:]],
                             [("r0198", R0198), ("r0199", self.release)])
        self.assertEqual((installed_release_id(self.release), installed_release_id(R0198)), ("r0199", "r0198"))
        for commit in REVIEWED:
            self.assertIsNone(installed_release_id(commit), commit)
        self.assertEqual(changes(R0198, self.release, "deploy/releases", "deploy/migration_authorizations", "deploy/updater_attestations"),
                         {f"A {MANIFEST}"})

    def test_manifest_declares_three_restarts_and_three_additive_migrations(self):
        manifest = application_manifest.validate_manifest_dict(self.manifest, source_label=MANIFEST)
        self.assertEqual((manifest.release_id, manifest.previous_release_id, manifest.minimum_updater_protocol_version),
                         ("r0199", "r0198", 5))
        self.assertEqual(self.manifest["minimum_supported_release_id"], "r0198")
        self.assertEqual((tuple(manifest.migrations_required), manifest.migration_compatibility), (tuple(MIGRATIONS), "additive"))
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
            manifest, self.release, ROOT, planner.app_label_paths_for_checkout(ROOT), R0198,
        )), [])

    def test_trusted_plan_restarts_web_engine_and_encoders_and_needs_no_manual_step(self):
        plan = self.plan()
        self.assertEqual(plan, self.plan(repo=repository()))
        self.assertEqual((plan.installed_release_id, plan.installed_commit, plan.target_commit, plan.releases_in_plan),
                         ("r0198", R0198, self.release, ("r0199",)))
        self.assertEqual(plan.services_requiring_restart, RESTARTS)
        self.assertTrue(plan_restarts_engine(plan))
        self.assertEqual((tuple(plan.migrations_required), plan.migration_compatibility), (tuple(MIGRATIONS), "additive"))
        self.assertEqual(trusted_release.manual_blockers(plan, known_units=self.units), ())
        for field in (*base.EMPTY_FIELDS, *base.FALSE_FIELDS, "protected_runtime", "protected_runtime_transition"):
            self.assertFalse(getattr(plan, field), field)

    def test_the_companion_authorizes_exactly_the_default_of_a_tracks_weight(self):
        for ref, digest in MIGRATIONS.items():
            self.assertEqual(hashlib.sha256(raw(self.release, f"library/migrations/{ref.split('.')[1]}.py")).hexdigest(), digest, ref)
        operation = MigrationLoader(None, ignore_no_migrations=True).disk_migrations[tuple(DEFAULT_WEIGHT[0].split(".", 1))].operations[DEFAULT_WEIGHT[1]]
        self.assertEqual((operation.model_name, operation.name, operation.field.default), ("track", "rotation_weight", 2))
        tip = introducing(COMPANION)
        if tip is None:
            self.skipTest("C is created only after R is immutable")
        self.assertEqual(git("rev-list", "--parents", "-n", "1", tip).split(), [tip, self.release])
        self.assertEqual(changes(self.release, tip), {f"A {COMPANION}"})
        text = raw(tip, COMPANION).decode()
        record = migration_authorization.parse_companion(text.encode())
        self.assertEqual(text, json.dumps(record, indent=2) + "\n")
        self.assertEqual((record["release_id"], record["target_commit"], record["manifest_sha256"]),
                         ("r0199", self.release, hashlib.sha256(self.raw.encode()).hexdigest()))
        self.assertEqual(frozenset(migration_authorization.validate_release_companion(
            ROOT, tip, release_id="r0199", release_commit=self.release, migrations_required=tuple(MIGRATIONS))), {IDENTITY})
        plan = self.plan(tip)
        # The station installs R, not the companion at the tip, and the companion does not change the fingerprint.
        self.assertEqual((plan.target_commit, plan.fingerprint), (self.release, self.plan().fingerprint))
        self.assertEqual(load_plan_authorizations(self.repo, tip, plan), {"r0199": {IDENTITY}})
        self.assertEqual(load_plan_authorizations(self.repo, self.release, plan), {})

    def test_the_authorization_covers_no_other_operation(self):
        items = [{"ref": ref, "migration_file_sha256": digest} for ref, digest in MIGRATIONS.items()]
        allowed = {"ref": DEFAULT_WEIGHT[0], "operation_index": DEFAULT_WEIGHT[1], "operation": DEFAULT_WEIGHT[2], "classification": "manual"}

        def covered(*operations, plan_items=items):
            return central_authorization_covers({"r0199": frozenset({IDENTITY})}, plan_items=plan_items, manual_operations=list(operations))
        self.assertTrue(covered(allowed))
        for change in ({"operation_index": 0}, {"operation_index": 1}, {"operation": "RunPython"}, {"operation": "RemoveField"}, {"ref": "library.0128_logitem_new_music_selection"},
                       {"ref": "library.0129_hybrid_promotion", "operation_index": 0}, {"ref": "library.0130_other"}):
            self.assertFalse(covered(allowed | change), change)
            self.assertFalse(covered(allowed, allowed | change), change)            # one more than authorized blocks all
        altered = [item | {"migration_file_sha256": "0" * 64} if item["ref"] == DEFAULT_WEIGHT[0] else item for item in items]
        self.assertFalse(covered(allowed, plan_items=altered))

    def test_an_older_station_is_told_to_install_r0198_first(self):
        with self.assertRaises(trusted_release.ReleaseError):
            trusted_release.derive_plan(self.repo, self.release, previous.R0197, "r0199", known_units=self.units)

    def test_protected_updater_classifier_units_static_and_dependencies_are_unchanged(self):
        """Generation 17 stays, so the recovery payload stays current."""
        for path in ("deploy/updater_runtime", "deploy/updater_attestations", "deploy/updater_bootstrap", "updatecenter/management/commands/updatecenter_probe.py",
                     "updatecenter/migration_authorization.py"):
            self.assertEqual(git("rev-parse", f"{self.release}:{path}"), git("rev-parse", f"{R0198}:{path}"), path)
        self.assertEqual(changes(R0198, self.release, "static", "deploy/*.service", "deploy/*.timer", "deploy/*.path", "deploy/*.conf", "deploy/*.sh",
                                 ":(glob)**/static/**", ":(glob)**/requirements*.txt"), set())
        self.assertEqual(changes(R0198, self.release, ":(glob)**/migrations/**"), {f"A library/migrations/{ref.split('.')[1]}.py" for ref in MIGRATIONS})

    def test_what_the_services_that_keep_running_are_is_that_of_r0198(self):
        for path in ("aircheck", "rbds", "active_messages", "spoken", "production", "weather", "isadoraair", "monitoring/services", "monitoring/management", "hardware/models.py",
                     "encoders/models.py", "encoders/services/preflight.py"):
            self.assertEqual(git("rev-parse", f"{self.release}:{path}"), git("rev-parse", f"{R0198}:{path}"), path)

    def test_encoder_format_ten_and_saved_scripts_of_format_nine(self):
        for commit, version in ((R0198, 9), (self.release, 10)):
            self.assertIn(f"ENCODER_CONFIG_FORMAT_VERSION = {version}", raw(commit, "encoders/services/lkg.py").decode().splitlines())
        from encoders.services.encoder_manager import without_shared_staging
        saved = self.blob("encoders/tests/data/r0198_airtap.liq")
        self.assertIn("atomic=true, temp_dir=", saved)
        repaired, separated = without_shared_staging(saved)
        self.assertGreaterEqual(separated, 1)
        self.assertNotIn("atomic=true, temp_dir=", repaired)
        self.assertEqual(repaired.count("try file.remove(staged) catch _ do () end"), separated)
        self.assertEqual(without_shared_staging(repaired), (repaired, 0))

    def test_release_documents_carry_the_contract(self):
        flat = lambda path: " ".join(self.blob(path).replace("**", "").replace("> ", "").split())      # noqa: E731
        notes = flat(NOTES)
        for text in (R0198, *MIGRATIONS, COMPANION, "the tip of `main` is one commit ahead", "The program stops for some seconds, and so does every internet stream", "The recovery payload stays current",
                     "Nobody stops or starts them", "No existing Track is changed", "The update does not run it", "The update does not switch it on", "only when measured audio proves",
                     "only what an identified card confirms as writable", "remove their own temporary file", "What is qualified, and what only a station can show", "a real Scarlett Solo. None was at hand",
                     "Keep the audio-gap diagnostics off", "Recovery is forward only", "2.8"):
            self.assertIn(text, notes, text)
        for station, path in GUIDES.items():
            with self.subTest(station=station):
                text_of, guide = self.blob(path), flat(path)
                for text in (R0198, *MIGRATIONS, f"This guide is for {station} only", "needs its own authorization", "Without all four, stop", "The tip of `main` is the migration authorization",
                             "The audio engine and the encoders restart", "so does every internet stream", "Do not stop the analyzer or the backup timer", "Leave the audio-gap diagnostics off",
                             "No upload is in progress", "Without a successful backup, stop", "the recovery payload is not refreshed", "it changes no Track's weight, no promotion setting and no enrollment",
                             "do not override it", "do not approve it", "Only Gunicorn, the engine and the encoders have a new `MainPID`", "back by themselves",
                             "Settings, enrollments, weights, Ready to Air and ISRC are unchanged", "must print nothing", "The status report stays fresh", "Listen to every stream",
                             "It is your decision, not part of the acceptance", "Filling older Tracks is a separate decision", "a separate decision, not part of the acceptance",
                             "Never try a control on a card that is on the air", "the nightly backup", "Never delete `analyzer.hold`", "Updates go forward only"):
                    self.assertIn(text, guide, text)
                self.assertEqual("mechanical disk" in guide, station == "WRJE")
                for text in ("Extended observation", "tick Enable audio-gap diagnostics", "The Scarlett Solo is a separate acceptance", "never with a microphone"):
                    self.assertEqual(text in guide, station == "KOGR", text)          # WRJE does not repeat this qualification
                self.assertNotRegex(text_of, r"systemctl (stop|start|restart|mask|disable) isadoraair-(analyze|backup)")
                self.assertNotRegex(text_of, r"(?m)^(?!Read \[ISRC\]).*backfill_isrc.*--apply")
                order = [text_of.index(text) for text in (
                    "## 1. Before", "**The audio-gap diagnostics are off.**", "tee ~/r0199-services-before.txt", "tee ~/r0199-units-before.txt", "> ~/r0199-tracks-before.txt", "## 2. Install",
                    "## 3. Verify the update", "sha256sum /opt/isadoraair/deploy/releases/r0199.json", "showmigrations library", "tee ~/r0199-services-after.txt",
                    "tee ~/r0199-units-after.txt", "> ~/r0199-tracks-after.txt", "## 4. The encoders", "## 5. The Library", "## 6. Promotion", "## 7. ISRC", "## 8. Audio-gap diagnostics",
                    "## 9. Sound card controls", "## 10. If something does not work")]
                self.assertEqual(order, sorted(order))
                for block in re.findall(r"```bash\n(.*?)```", text_of, re.S):
                    subprocess.run(["bash", "-n"], input=block, text=True, check=True)
                for target in re.findall(r"\]\(([^)#]+)", text_of):
                    self.assertTrue((ROOT / path).parent.joinpath(target).is_file(), target)

    def test_what_the_guides_look_for_is_what_the_pages_say(self):
        for path, texts in {
            "library/templates/library/dashboard.html": (">Wt.</th>", ">New</th>"),
            "library/templates/library/library.html": (">Wt <",),
            "library/templates/library/track_detail.html": ("<label>Bitrate</label>",),
            "library/models.py": ("Hybrid: targeted exposure, followed by weighted preference",),
            "hardware/models.py": ("Enable audio-gap diagnostics",),
            "encoders/services/encoder_manager.py": ('"telemetry: #{name} could not be written', "is written again after", 'f"liquidsoap_silence_{slug}.json"'),
            "hardware/admin.py": ("it could not be confirmed that it can be changed",),
        }.items():
            for text in texts:
                self.assertIn(text, self.blob(path), path)


class R0199GuideCommandTests(pages.Pages):
    """The program of the guides only reads, and notices every kind of change that the update must not make."""

    def test_the_read_only_program_of_the_guides_runs_and_notices_a_change(self):
        policy = RotationPolicy.ensure()
        track = self.track(title="1", rotation_weight=3, isrc="USRC17607839")
        new = NewMusicTrack.objects.create(track=self.track(title="2"), title="2", origin="enrolled", started_at=timezone.now())
        for path in GUIDES.values():
            programs = re.findall(r"manage\.py shell -v 0 -c '([^']*)'", git("show", f"{release_identity()}:{path}"))
            self.assertEqual((len(programs), len(set(programs))), (2, 1), path)

            def said():
                out, count = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(count):
                    exec(compile(programs[0], path, "exec"), {})
                return out.getvalue(), count.getvalue()
            before, counts = said()
            self.assertIn(f"{track.pk} ready True weight 3 isrc USRC17607839\n", before)
            self.assertIn(" setting promotion=disabled\n", before)
            self.assertRegex(counts, r"(?m)^weight 3 Tracks [1-9]\d*$")
            self.assertIn("promotion disabled\n", counts)
            for model, pk, field, value in ((Track, track.pk, "rotation_weight", 2), (Track, track.pk, "ready2air", False), (Track, track.pk, "isrc", ""),
                                            (RotationPolicy, policy.pk, "promotion", "hybrid"), (RotationPolicy, policy.pk, "weight_5", 7.0),
                                            (NewMusicTrack, new.pk, "ended_at", timezone.now())):
                rows = model.objects.filter(pk=pk)
                former = rows.values_list(field, flat=True).get()
                rows.update(**{field: value})
                self.assertNotEqual(said()[0], before, field)
                rows.update(**{field: former})
            self.assertEqual(said()[0], before)


class R0199MigrationContractTests(TransactionTestCase):
    def test_protected_probe_classifies_applies_and_keeps_what_is_recorded(self):
        release = release_identity()
        repo = repository()
        units = trusted_release.resolve_known_managed_units(active_policy=active_policy())
        plan = trusted_release.derive_plan(repo, release, R0198, "r0199", known_units=units)
        executor = MigrationExecutor(connection)
        leaves = executor.loader.graph.leaf_nodes()
        nodes = {tuple(ref.split(".", 1)) for ref in MIGRATIONS}
        baseline = sorted(set(leaves) - {*nodes, *LATER_MIGRATIONS} | {("library", "0126_rotation_policy_new_music")})
        try:
            executor.migrate(baseline)
            apps = executor.loader.project_state(baseline).apps
            kind, _ = apps.get_model("library", "CategoryKind").objects.get_or_create(code="music", defaults={"name": "Music"})
            category = apps.get_model("library", "Category").objects.create(code="Example", name="Example", kind=kind)
            artist = apps.get_model("library", "Artist").objects.create(name="Example")
            tracks, policies, exceptions, enrollments, logs, items = [apps.get_model("library", name).objects for name in (
                "Track", "RotationPolicy", "RotationPolicyCategory", "NewMusicTrack", "PlaylistLog", "LogItem")]
            for number in range(6):
                tracks.create(title=str(number), artist=artist, category=category, filepath=f"/nonexistent/{number}.flac", ready2air=number % 2 == 0, rotation_weight=number)
            track = tracks.get(title="5")
            policies.all().delete()
            policy = policies.create(promotion="targeted", weight_5=4.5)
            exceptions.create(policy=policy, category=category, target_spins=2)
            enrollments.create(track=track, title="5", origin="enrolled", started_at=timezone.now())
            log = logs.create(date=date(2027, 1, 2), hour=3)
            items.create(playlist_log=log, position=1, track=track, scheduled_time=timezone.now())

            def recorded():
                return [list(model.order_by("pk").values()) for model in (tracks, policies, exceptions, enrollments, logs, items)]
            before = recorded()
            raw_probe = build_probe_payload(release_id="r0199", target_commit=release)
            probe = _strict_probe(json.dumps(raw_probe).encode(), review_context=True)
            self.assertEqual(probe["manifest_sha256"], hashlib.sha256((ROOT / MANIFEST).read_bytes()).hexdigest())
            # The probe describes the whole checkout, which may be newer than r0199.
            self.assertEqual(sorted(entry["ref"] for entry in probe["plan"]), sorted((*MIGRATIONS, *LATER_REFS)))
            probe = dict(probe, plan=[entry for entry in probe["plan"] if entry["ref"] in MIGRATIONS],
                         nodes={ref: parents for ref, parents in probe["nodes"].items() if ref not in LATER_REFS},
                         manual_operations=[entry for entry in probe["manual_operations"] if entry["ref"] not in LATER_REFS])
            self.assertEqual([[(entry["operation"], entry["classification"]) for entry in migration["operations"]] for migration in probe["plan"]],
                             [[("AlterField", "additive"), ("AlterField", "additive"), ("AlterField", "manual")],
                              [("AddField", "additive"), ("AddField", "additive")], [("AlterField", "additive")]])
            self.assertEqual([(entry["ref"], entry["operation_index"], entry["operation"]) for entry in probe["manual_operations"]], [DEFAULT_WEIGHT])
            self.assertEqual(probe["conflicts"], {})
            current = {"nodes": {ref: parents for ref, parents in probe["nodes"].items() if ref not in MIGRATIONS}}
            verifier = Executor.__new__(Executor)
            verifier.repository = repo
            verifier.store, verifier.approval_store = Mock(), Mock()
            verifier.approval_store.find.return_value = None

            def validate(trusted, described=probe):
                return list(verifier._validate_target_schema(plan, described, current, "r0199-fixture",
                                                             migration_already_started=False, trusted_tip=trusted))
            with self.assertRaises(ExecutionError) as refused:                  # without C the update would stop before any change
                validate(release)
            self.assertEqual(refused.exception.classification, "MIGRATION_OPERATION_MANUAL")
            verifier.approval_store.reset_mock()
            if tip := introducing(COMPANION):
                self.assertEqual(validate(tip), list(MIGRATIONS))
                self.assertEqual(verifier.last_authorization_source, "central")
                verifier.approval_store.find.assert_not_called()
                other = copy.deepcopy(probe)                                    # one more manual operation, in a migration that is not authorized
                other["plan"][1]["operations"][0]["classification"] = "manual"
                other["manual_operations"].append(other["plan"][1]["operations"][0] | {"ref": "library.0128_logitem_new_music_selection", "operation_index": 0})
                altered = copy.deepcopy(probe)                                  # the authorized one, in a file with other contents
                altered["plan"][0]["migration_file_sha256"] = "0" * 64
                for described in (other, altered):
                    with self.assertRaises(ExecutionError):
                        validate(tip, described)

            MigrationExecutor(connection).migrate(leaves)
            self.assertEqual(recorded(), before)                # every weight, setting, exception and enrollment
            # A service still running r0198 goes on writing queue rows and Tracks without the new columns.
            items.create(playlist_log=log, position=2, track=track, scheduled_time=timezone.now())
            with connection.cursor() as cursor:
                cursor.execute("SELECT DISTINCT new_music_selection, new_music_selection_track_id FROM library_logitem")
                self.assertEqual(cursor.fetchall(), [(None, None)])
            self.assertEqual(Track(title="new").rotation_weight, 2)
            logs.all().delete()
            enrollments.all().delete()
            policies.all().delete()
            tracks.all().delete()
            final = build_probe_payload(release_id="r0199", target_commit=release)
            self.assertEqual((final["plan"], final["applied"]), ([], sorted(probe["applied"] + [*MIGRATIONS, *LATER_REFS])))
        finally:
            MigrationExecutor(connection).migrate(leaves)
