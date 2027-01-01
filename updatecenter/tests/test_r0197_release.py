"""Immutable r0197 release contract: one analysis, deletions that finish, and `sync_track_file` under the analyzer's lock, from r0196.

One release commit on the accepted candidate. Both migrations are additive for the updater itself, so there is no authorization commit."""

import contextlib
import hashlib
import io
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import Mock, patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.db.models import F
from django.test import SimpleTestCase, TestCase, TransactionTestCase
from django.utils import timezone

from . import test_r0196_release as previous
from .test_r0167_release import active_policy
from isadoraair_updater import release as trusted_release
from isadoraair_updater.chain import SinglePassRepository
from isadoraair_updater.executor import Executor, _strict_probe
from isadoraair_updater.migration_authorization import load_plan_authorizations
from isadoraair_updater.process import CommandRunner

from library.models import Artist, Category, CategoryKind, DeletedTrackFile, Track
from library.services import guarded_deletion, media_review, track_deletion
from library.services.engine_restart_safety import plan_restarts_engine
from library.tests import test_deletion_lifecycle as lifecycle
from library.tests.test_guarded_deletion import fresh_engine
from monitoring.services.release_status import installed_release_id
from updatecenter import cross_check, manifest as application_manifest, planner
from updatecenter.management.commands.updatecenter_probe import build_probe_payload


ROOT, git, repository, base = previous.ROOT, previous.git, previous.repository, previous.base
raw, changes, introducing = previous.raw, previous.changes, previous.introducing
# The r0196 release commit, which the stations run, and its migration authorization, the published main.
R0196 = "e8e01071fffa6e1eaa395e78b12ebcabfc1e7eb3"
R0196_TREE = "6cf99374121d63544529cafc05642912b0ad78ad"
R0196_TIP = "8c71374193032c5f0709d1672ea0647a4f253d2a"
# The engineering commits, newest first. The first, the direct parent, is the accepted candidate.
REVIEWED = ("555dcc93c1ee048ea63b07d25bc75cd0e2f17339",
            "5f0c6cc14ac6a804e2d4164bbdbf394e88cd96f2",
            "7b12bb7b3b753db326391028fc8a1509c4296a0d",
            "ee52ef191984ca931dbc06aa254835122d1c0c94",
            "7338f54fccf9fb349eef78ae3c7d812e208b859c",
            "078acd5a68dddba2b49c0b378939ca98fe11ae3d",
            "f7eb2562ae2485e8314dde05f7214d19a57062fe",
            "903a6c0443aa69b34ae3a7bc5d956233603edcae",
            "e04fcd32058104a3fdeea78133aecb99b1241d48",
            "ea230d2a10085e1975f70692a4df37bf6869f6ef",
            "68306e384f2e387128e75595a0654f6f1f24c40d",
            "071da01720c29601e20a73f886b4e7251c1071cc")
ACCEPTED_TREE = "ad3ed3ba4dba6bad63eb056816a2b941b2483ce2"
MIGRATIONS = ("library.0124_analysis_backend_retired", "library.0125_deleted_track_file")
MIGRATION_SHA256 = ("edafb484b08dfad0efd93fec9da802df8748c2ef7c426a4ffb4b1949553efe01",
                    "80ab3efebe02bd238dc16acb8c7eb35fb62d33c17c1189035ff3020e9584d3e0")
MANIFEST = "deploy/releases/r0197.json"
COMPANION = "deploy/migration_authorizations/r0197.json"
NOTES = "docs/releases/r0197.md"
CLOSEOUT = "docs/roadmap/2_29_TIER_1_CLOSEOUT.md"
GUIDES = {station: f"docs/releases/r0197_installation_{station.lower()}.md" for station in ("KOGR", "WRJE")}
RELEASE_FILES = {MANIFEST, NOTES, CLOSEOUT, *GUIDES.values(), "updatecenter/tests/test_r0197_release.py"}
#: Every file outside documentation and tests that differs from r0196.
PRODUCT = {
    "M isadoraair/settings.py",
    "M library/admin.py",
    "M library/management/commands/analyze_tracks.py",
    "M library/management/commands/find_orphaned_tracks.py",
    "M library/management/commands/import_songs.py",
    "M library/management/commands/remove_track_file.py",
    "M library/management/commands/sync_track_file.py",
    "A library/migrations/0124_analysis_backend_retired.py",
    "A library/migrations/0125_deleted_track_file.py",
    "M library/models.py",
    "M library/services/analysis_backend.py",
    "M library/services/analysis_jobs.py",
    "M library/services/analysis_worker.py",
    "M library/services/bulk_remediation.py",
    "M library/services/deliveries.py",
    "M library/services/flac_conversion.py",
    "M library/services/guarded_deletion.py",
    "M library/services/library_duplicate_resolution.py",
    "M library/services/library_reconciliation.py",
    "M library/services/library_registration.py",
    "M library/services/media_import.py",
    "M library/services/media_publication.py",
    "M library/services/stereo_analysis.py",
    "M library/services/track_deletion.py",
    "M library/services/track_split.py",
    "A library/services/unregistered_deletion.py",
    "M library/templates/library/library.html",
    "M library/templates/library/reconciliation.html",
    "M library/templates/library/track_detail.html",
    "M library/urls.py",
    "M library/views.py",
    "M library/views_split.py",
    "M weather/publication.py",
}
RESTARTS = ("isadoraair-gunicorn",)
# Migrations introduced by later releases. They are not part of r0197's contract and are not applied at its baseline.
LATER_MIGRATIONS = (("library", "0126_rotation_policy_new_music"), ("library", "0127_default_weight_two"), ("library", "0128_logitem_new_music_selection"),
                    ("library", "0129_hybrid_promotion"))
LATER_REFS = tuple(f"{app}.{name}" for app, name in LATER_MIGRATIONS)


def release_identity():
    commit = introducing(MANIFEST)
    assert commit, "r0197 has not been committed"
    return commit


class R0197ReleaseContractTests(SimpleTestCase):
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

    def test_history_is_linear_from_r0196_through_the_reviewed_commits(self):
        self.assertEqual(git("rev-parse", f"{R0196}^{{tree}}"), R0196_TREE)
        self.assertEqual(git("rev-parse", f"{REVIEWED[0]}^{{tree}}"), ACCEPTED_TREE)
        line = [self.release, *REVIEWED, R0196_TIP, R0196]
        self.assertEqual(git("rev-list", "--parents", f"{R0196}..{self.release}").splitlines(),
                         [f"{commit} {parent}" for commit, parent in zip(line, line[1:])])      # no merges: GitHub rule on main

    def test_the_release_is_the_reviewed_product_and_six_files(self):
        self.assertEqual(changes(REVIEWED[0], self.release), {f"A {path}" for path in RELEASE_FILES})
        self.assertEqual(changes(R0196, self.release, ".", ":!docs", ":!*.md", ":(exclude,glob)**/tests/**", f":!{MANIFEST}",
                                 f":!{previous.COMPANION}"), PRODUCT)

    def test_chain_identifies_r0197_only_at_introduction(self):
        for chain in (self.chain, trusted_release.load_chain(repository(), self.release)):
            self.assertEqual([entry.manifest.release_id for entry in chain], [f"r{number:04d}" for number in range(1, 198)])
            self.assertEqual([(entry.manifest.release_id, entry.commit) for entry in chain[-2:]],
                             [("r0196", R0196), ("r0197", self.release)])
        self.assertEqual((installed_release_id(self.release), installed_release_id(R0196)), ("r0197", "r0196"))
        for commit in REVIEWED:
            self.assertIsNone(installed_release_id(commit), commit)
        self.assertEqual(changes(R0196, self.release, "deploy/releases", "deploy/migration_authorizations", "deploy/updater_attestations"),
                         {f"A {MANIFEST}", f"A {previous.COMPANION}"})

    def test_manifest_declares_one_restart_and_two_additive_migrations(self):
        manifest = application_manifest.validate_manifest_dict(self.manifest, source_label=MANIFEST)
        self.assertEqual((manifest.release_id, manifest.previous_release_id, manifest.minimum_updater_protocol_version),
                         ("r0197", "r0196", 5))
        self.assertEqual(self.manifest["minimum_supported_release_id"], "r0196")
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
            manifest, self.release, ROOT, planner.app_label_paths_for_checkout(ROOT), R0196,
        )), [])

    def test_trusted_plan_restarts_gunicorn_only_and_needs_no_manual_step(self):
        plans = [trusted_release.derive_plan(repo, self.release, R0196, "r0197", known_units=self.units) for repo in (self.repo, repository())]
        plan = plans[0]
        self.assertEqual(plan, plans[1])
        self.assertEqual((plan.installed_release_id, plan.installed_commit, plan.target_commit, plan.releases_in_plan),
                         ("r0196", R0196, self.release, ("r0197",)))
        self.assertEqual(plan.services_requiring_restart, RESTARTS)
        self.assertFalse(plan_restarts_engine(plan))
        self.assertEqual((tuple(plan.migrations_required), plan.migration_compatibility), (MIGRATIONS, "additive"))
        self.assertEqual(trusted_release.manual_blockers(plan, known_units=self.units), ())
        for field in (*base.EMPTY_FIELDS, *base.FALSE_FIELDS, "protected_runtime", "protected_runtime_transition"):
            self.assertFalse(getattr(plan, field), field)

    def test_no_migration_authorization_exists_or_is_needed(self):
        self.assertIsNone(introducing(COMPANION))
        for ref, digest in zip(MIGRATIONS, MIGRATION_SHA256):
            self.assertEqual(hashlib.sha256(raw(self.release, f"library/migrations/{ref.split('.')[1]}.py")).hexdigest(), digest, ref)
        plan = trusted_release.derive_plan(self.repo, self.release, R0196, "r0197", known_units=self.units)
        self.assertEqual(load_plan_authorizations(self.repo, self.release, plan), {})

    def test_an_older_station_is_told_to_install_r0196_first(self):
        with self.assertRaises(trusted_release.ReleaseError):
            trusted_release.derive_plan(self.repo, self.release, previous.R0195, "r0197", known_units=self.units)

    def test_protected_updater_units_static_and_dependencies_are_unchanged(self):
        """Generation 17 stays, so the recovery payload stays current."""
        for path in ("deploy/updater_runtime", "deploy/updater_attestations", "deploy/updater_bootstrap"):
            self.assertEqual(git("rev-parse", f"{self.release}:{path}"), git("rev-parse", f"{R0196}:{path}"), path)
        self.assertEqual(changes(R0196, self.release, "static", "deploy/*.service", "deploy/*.timer", "deploy/*.path", "deploy/*.conf",
                                 ":(glob)**/static/**", ":(glob)**/requirements*.txt"), set())
        self.assertEqual(changes(R0196, self.release, ":(glob)**/migrations/**"), {f"A library/migrations/{ref.split('.')[1]}.py" for ref in MIGRATIONS})

    def test_the_playout_the_streams_and_the_diagnostic_instruments_are_those_of_r0196(self):
        """None of the services that keep running needs the new code."""
        for path in ("library/services/engine.py", "encoders", "aircheck", "monitoring", "hardware", "rbds", "active_messages", "spoken", "production",
                     "library/services/audio_gap_history.py", "library/services/audio_gap_events.py", "library/management/commands/collect_audio_gap.py"):
            self.assertEqual(git("rev-parse", f"{self.release}:{path}"), git("rev-parse", f"{R0196}:{path}"), path)

    def test_release_documents_carry_the_contract(self):
        flat = lambda path: " ".join(self.blob(path).replace("**", "").replace("> ", "").split())      # noqa: E731
        notes = flat(NOTES)
        for text in (R0196, *MIGRATIONS, "The audio engine and the encoders keep running", "The recovery payload stays current", "Nobody stops or starts them",
                     "D4-P is the only analysis", "Nothing is analyzed again because of it", "No migration authorization is needed", "registers a file before it is analyzed",
                     "Publication paths outside the shared lock", "The decoder could not work while a delivery came without the lock", "Uncertain storage",
                     "Same-size deliveries after a disk has another device number", "Files that deletions left behind before r0197", "stays as the operator left it, on or off",
                     "Recovery is forward only", "Bidirectional Metadata Synchronization", "1.24", "The investigation of audio gaps stays deferred"):
            self.assertIn(text, notes, text)
        closeout = flat(CLOSEOUT)
        for text in ("Status: proposed. Tier 1 is not complete yet.", "both stations have accepted", "1.24", "3.11", "Accepted on: KOGR ________ WRJE ________"):
            self.assertIn(text, closeout, text)
        for station, path in GUIDES.items():
            with self.subTest(station=station):
                text_of, guide = self.blob(path), flat(path)
                for text in (R0196, f"This guide is for {station} only", "needs its own authorization", "Without all four, stop", "there is no migration authorization after it",
                             "The audio engine and the encoders are not restarted", "Do not stop the analyzer or the backup timer", "No upload is in progress",
                             "Without a successful backup, stop", "the recovery payload is not refreshed", "Only Gunicorn has a new `MainPID`",
                             "Those of the engine and of the encoders are unchanged", "back by themselves", "What was there is unchanged", "must print nothing",
                             "Only disposable audio is used", "do not unmount a disk", "no clock, fill, rotation or playlist uses", "An acceptance is no approval for the air",
                             "do not try it with the station's own files", "Delete nothing that you do not know", "the nightly backup", "2.29 Tier 1 is complete only when both stations have accepted",
                             "Never delete `analyzer.hold`", "Updates go forward only"):
                    self.assertIn(text, guide, text)
                self.assertEqual("mechanical disk" in guide, station == "WRJE")
                self.assertNotRegex(text_of, r"systemctl (stop|start|restart|mask|disable) isadoraair-(analyze|backup|engine|encoders)|umount")
                order = [text_of.index(text) for text in (
                    "## 1. Before", "tee ~/r0197-services-before.txt", "tee ~/r0197-units-before.txt", "> ~/r0197-tracks-before.txt", "## 2. Install", "## 3. Verify the update",
                    "sha256sum /opt/isadoraair/deploy/releases/r0197.json", "showmigrations library", "tee ~/r0197-services-after.txt",
                    "tee ~/r0197-units-after.txt", "> ~/r0197-tracks-after.txt", "## 4. The test files", "## 5. `sync_track_file`", "## 6. Deleting Tracks",
                    "## 7. Unregistered files", "nothing left", "## 8. Station acceptance", "## 9. If something does not work")]
                self.assertEqual(order, sorted(order))
                for block in re.findall(r"```bash\n(.*?)```", text_of, re.S):
                    subprocess.run(["bash", "-n"], input=block, text=True, check=True)
                for target in re.findall(r"\]\(([^)#]+)", text_of):
                    self.assertTrue((ROOT / path).parent.joinpath(target).is_file(), target)

    def test_what_the_guides_look_for_is_what_the_pages_say(self):
        for path, texts in {
            "library/templates/library/reconciliation.html": ("Files and duplicates", "Run reconciliation", "Integrity evidence", "Files at most", "Minutes at most",
                                                              "Refresh the selected waveforms", "Unregistered file", "'Delete File…'", "'Delete Selected…'",
                                                              "'Delete this file permanently'", "'Keep the file' : 'Dismiss'", "tried again automatically"),
            "library/templates/library/_media_review.html": ("'Accept as-is…'", "' Switch Ready to Air on'", "Accepted as-is"),
            "library/templates/library/track_detail.html": (">Delete Track</button>", ">Reanalyze Track</button>"),
            "library/services/track_deletion.py": ("another file has taken its place", "a disk may "),
            "library/management/commands/sync_track_file.py": ("left its analysis to the background analyzer", "refreshed analysis.", "analysis failed",
                                                                "accepted this recording, so the Track stays as it is"),
        }.items():
            for text in texts:
                self.assertIn(text, self.blob(path), path)
        self.assertNotIn("analysis_backend", self.blob("library/admin.py"))


class R0197GuideCommandTests(TestCase):
    def test_the_read_only_program_of_the_guides_runs_and_notices_a_change(self):
        kind, _ = CategoryKind.objects.get_or_create(code="music", defaults={"name": "Music"})
        category = Category.objects.create(code="Example", name="Example", kind=kind)
        track = Track.objects.create(title="1", artist=Artist.objects.create(name="Example"), category=category, filepath="/nonexistent/1.flac")
        wave = Path(self.enterContext(tempfile.TemporaryDirectory()), "1.json")
        wave.write_text("{}")
        Track.objects.filter(pk=track.pk).update(waveform_path=str(wave))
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
            wave.write_text(wave.read_text() + " ")
            self.assertNotEqual(said(), before, "the waveform")
            Track.objects.filter(pk=track.pk).update(ready2air=False)


class R0197GuideWalkTests(lifecycle._Managed):
    """The guide's own commands make the test files; then its parts 5 and 6 on them, with the texts that it promises."""

    def test_sync_acceptance_and_deletion_as_the_guides_say(self):
        text = git("show", f"{release_identity()}:{GUIDES['KOGR']}")
        self.assertEqual(text[text.index("## 5. `sync"):text.index("3. **While")], (other := git("show", f"{release_identity()}:{GUIDES['WRJE']}"))[other.index("## 5. `sync"):other.index("3. **While")])
        fresh_engine(self)
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "anoisesrc=d=170:r=44100:a=0.3", "-ac", "2", "-c:a", "flac", home / "song.flac"], check=True)
        make = next(block for block in re.findall(r"```bash\n(.*?)```", text, re.S) if block.startswith('SONG="'))
        subprocess.run(["bash", "-e"], input=make.replace("/path/of/a/song.flac", str(home / "song.flac")), text=True, check=True, capture_output=True, env={**os.environ, "HOME": str(home)})
        made = [home / f"r0197-test-{number}.flac" for number in range(1, 6)]
        self.assertTrue(all(path.stat().st_size > 1_000_000 for path in made))
        folder = self.media / "WAVETEST"

        def sync(number, *, copy=True):
            path = folder / made[number - 1].name
            if copy:
                path.write_bytes(made[number - 1].read_bytes())
            out = io.StringIO()
            call_command("sync_track_file", str(path), stdout=out)
            return Track.objects.get(filepath=str(path)), out.getvalue()
        two, said = sync(2)
        self.assertIn("refreshed analysis.", said)
        self.assertTrue(two.ready2air and two.next_start_seconds)
        self.hold.touch()                                       # somebody else has the analyzer
        three, said = sync(3)
        self.hold.unlink()
        self.assertIn("left its analysis to the background analyzer", said)
        with self.assertRaisesRegex(CommandError, "analysis failed"):
            sync(5)
        five = Track.objects.get(filepath=str(folder / made[4].name))
        self.assertFalse(five.ready2air)
        self.run_worker()
        self.assertTrue(Track.objects.get(pk=three.pk).next_start_seconds)
        media_review.decide(five.pk, "accept", user=self.user, token=media_review.describe(five.pk)["token"], reason="", ready=False)
        with self.assertRaisesRegex(CommandError, "an operator has accepted this recording, so the Track stays as it is"):
            sync(5, copy=False)
        five.refresh_from_db()
        self.assertEqual((five.ready2air, media_review.describe(five.pk)["state"]), (False, "accepted"))
        four, _ = sync(4)

        def delete(track):
            with self.captureOnCommitCallbacks(execute=True):           # the removal follows the commit
                cleanup, reasons = guarded_deletion.delete(track.pk, check=guarded_deletion.operator_check(), user=self.user)
            self.assertEqual(reasons, [])
            return cleanup
        with patch.object(track_deletion, "SOURCE_FRESHNESS_GRACE_SECONDS", 60):
            Path(two.filepath).touch()
            self.assertRegex(delete(two).message, "changed within the last minute.*It is removed automatically")
            Path(three.filepath).touch()
            self.assertEqual(delete(three).outcome, "pending")
            Path(three.filepath).write_bytes(made[3].read_bytes())
        with patch.object(track_deletion, "SOURCE_FRESHNESS_GRACE_SECONDS", 0):
            DeletedTrackFile.objects.update(next_attempt_at=timezone.now())
            track_deletion.run_due()
            self.assertFalse(Path(two.filepath).exists())
            self.assertTrue(Path(three.filepath).exists())
            note = DeletedTrackFile.objects.get(deleted_track_id=three.pk)
            self.assertEqual((note.state, track_deletion.REASONS[note.outcome]), ("attention", "another file has taken its place since"))
            os.link(four.filepath, folder / "r0197-test-4b.flac")
            self.assertIn("more than one name", delete(four).message)
            self.assertEqual(delete(five).outcome, "deleted")
        self.assertFalse(Path(five.filepath).exists())


class R0197MigrationContractTests(TransactionTestCase):
    def test_protected_probe_accepts_applies_and_keeps_what_is_recorded(self):
        release = release_identity()
        repo = repository()
        units = trusted_release.resolve_known_managed_units(active_policy=active_policy())
        plan = trusted_release.derive_plan(repo, release, R0196, "r0197", known_units=units)
        executor = MigrationExecutor(connection)
        leaves = executor.loader.graph.leaf_nodes()
        nodes = {tuple(ref.split(".", 1)) for ref in MIGRATIONS}
        baseline = sorted(set(leaves) - {*nodes, *LATER_MIGRATIONS} | {("library", "0123_registration_source")})
        try:
            executor.migrate(baseline)
            apps = executor.loader.project_state(baseline).apps
            kind, _ = apps.get_model("library", "CategoryKind").objects.get_or_create(code="music", defaults={"name": "Music"})
            category = apps.get_model("library", "Category").objects.create(code="Example", name="Example", kind=kind, analysis_backend="legacy")
            artist = apps.get_model("library", "Artist").objects.create(name="Example")
            tracks, jobs, configs, categories = [apps.get_model("library", name).objects for name in ("Track", "TrackAnalysisJob", "AnalysisConfig", "Category")]
            configs.update_or_create(pk=1, defaults={"track_analysis_backend": "legacy"})
            track = tracks.create(title="1", artist=artist, category=category, filepath="/nonexistent/1.flac", ready2air=True, cue_in_seconds=1.5)
            jobs.create(track=track, state="completed", origin="import", requested_at=timezone.now())

            def recorded():
                return [list(model.order_by("pk").values()) for model in (tracks, jobs, configs, categories)]
            before = recorded()
            raw_probe = build_probe_payload(release_id="r0197", target_commit=release)
            probe = _strict_probe(json.dumps(raw_probe).encode(), review_context=True)
            self.assertEqual(probe["manifest_sha256"], hashlib.sha256((ROOT / MANIFEST).read_bytes()).hexdigest())
            # The probe describes the whole checkout, which may be newer than r0197.
            self.assertEqual(sorted(entry["ref"] for entry in probe["plan"]), sorted((*MIGRATIONS, *LATER_REFS)))
            probe = dict(probe, plan=[entry for entry in probe["plan"] if entry["ref"] in MIGRATIONS],
                         nodes={ref: parents for ref, parents in probe["nodes"].items() if ref not in LATER_REFS},
                         manual_operations=[entry for entry in probe["manual_operations"] if entry["ref"] not in LATER_REFS])
            self.assertEqual([[(entry["operation"], entry["classification"]) for entry in migration["operations"]] for migration in probe["plan"]],
                             [[("AlterField", "additive"), ("AlterField", "additive")], [("CreateModel", "additive")]])
            self.assertEqual((probe["manual_operations"], probe["conflicts"]), ([], {}))
            current = {"nodes": {ref: parents for ref, parents in probe["nodes"].items() if ref not in MIGRATIONS}}
            verifier = Executor.__new__(Executor)
            verifier.repository = repo
            verifier.store, verifier.approval_store = Mock(), Mock()
            verifier.approval_store.find.return_value = None
            # Without any authorization and without an operator's approval.
            self.assertEqual(list(verifier._validate_target_schema(plan, probe, current, "r0197-fixture", migration_already_started=False, trusted_tip=release)),
                             list(MIGRATIONS))

            MigrationExecutor(connection).migrate(leaves)
            self.assertEqual(recorded(), before)
            self.assertEqual(DeletedTrackFile.objects.count(), 0)
            # A service still running r0196 goes on reading, adding and deleting rows; it knows nothing of the new table.
            other = tracks.create(title="2", artist=artist, category=category, filepath="/nonexistent/2.flac")
            jobs.create(track=other, state="pending", origin="import", requested_at=timezone.now())
            jobs.all().delete()
            tracks.all().delete()
            self.assertEqual(DeletedTrackFile.objects.count(), 0)
            final = build_probe_payload(release_id="r0197", target_commit=release)
            self.assertEqual((final["plan"], final["applied"]), ([], sorted(probe["applied"] + [*MIGRATIONS, *LATER_REFS])))
        finally:
            MigrationExecutor(connection).migrate(leaves)
