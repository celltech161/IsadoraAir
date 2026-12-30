"""Immutable r0192 release contract: disaster recovery corrections and Track Splitting polish, from r0191."""

import json
import re
import subprocess

from django.test import SimpleTestCase

from . import test_r0191_release as previous
from .test_r0167_release import active_policy
from isadoraair_updater import release as trusted_release
from isadoraair_updater.chain import SinglePassRepository
from isadoraair_updater.migration_authorization import load_plan_authorizations
from isadoraair_updater.process import CommandRunner

from library.services.engine_restart_safety import plan_restarts_engine
from monitoring.services.release_status import installed_release_id
from updatecenter import cross_check, manifest as application_manifest, planner


ROOT, git, repository, base = previous.ROOT, previous.git, previous.repository, previous.base
raw, changes = previous.raw, previous.changes
# The r0191 release commit (published main).
R0191 = "f8bf4b4c8830f8d51ac995813bef99da90fd115d"
R0191_TREE = "70a23f482b349b42fafc18c31e63378cbe4bb124"
# The engineering commits, newest first. The first, the direct parent, is the final candidate.
REVIEWED = ("ed2f7458e69e1099acb18d368a718555fa3039d0",
            "f7605a254b783149b08b9c9bdfe8f234491419f1",
            "80e6605acc37f1a7324bd7063fdc0377172265f0",
            "55cf05c388366bdf2d46d72905637a166541526a",
            "682cf1c7c23334302823969905c8ad6d2e0da468",
            "91fbd210c559f8ddf6ea0593c5625decf8e867ee",
            "be39a5912d932d6fd1a3a4d2c1bcea05cc21f190",
            "78a7206f056d170314a508ac68a7aa1a66885c53",
            "f2e141ac752bf0c90c39c4db3a8143d159216f2a",
            "cdf22dfc0dad5462e6b18074134cc0286ce5f0f8",
            "1417c1de2d0f7f6adcc0f8a05b74f5f03e853129",
            "20bd9b302905e51799d4409f3f94daa82d8638c3",
            "ca779562eeb5d7634a4ba79c50cb5cdb65430ec8",
            "8f1cc7ea22ee77c1520d807d85e15cffcf089def",
            "9d650d498c00c2754221e25949f692c3e9281c1a",
            "dfc063860af064eb5db98e139c0ab291b5863090",
            "9b324403f27b131fe0bc0c3fe7d8258b97a45c8e",
            "870323cdb9fbb141c630d1f52286306c5600045c",
            "26298364efd5e53fc6d29afd9d02522d4711e01c",
            "28c2b07c893fd3ff96b2212ca9c5beea2a2f7b5e",
            "a46d956890d3daed7ddb40ed4c3a9926104bf008",
            "1b8d9b97b34a94b26b236a8a8c5b32266d24d842")
ACCEPTED_TREE = "3adab2676ff27e7d26c51f83c72a52d870666792"
MANIFEST = "deploy/releases/r0192.json"
NOTES = "docs/releases/r0192.md"
GUIDES = {station: f"docs/releases/r0192_installation_{station.lower()}.md" for station in ("KOGR", "WRJE")}
RELEASE_FILES = {MANIFEST, NOTES, *GUIDES.values(), "updatecenter/tests/test_r0192_release.py"}
#: Every file outside documentation and tests that differs from r0191.
PRODUCT = {
    "M deploy/backup_isadoraair.sh",
    "A deploy/embed_recovery_bundles.sh",
    "M deploy/encrypt_recovery_credentials.sh",
    "A deploy/finish_recovery.sh",
    "M deploy/make_recovery_ready_archive.sh",
    "M deploy/packages-ubuntu-26.04.txt",
    "M deploy/recover_from_backup.sh",
    "M deploy/restore/20-application.sh",
    "M deploy/restore/30-postgresql.sh",
    "M deploy/restore/60-python.sh",
    "M deploy/restore/70-tts.sh",
    "M deploy/restore/80-companions.sh",
    "M deploy/restore/90-system-config.sh",
    "M deploy/restore/95-validate.sh",
    "A deploy/restore/ignored_runtime_files.py",
    "M deploy/restore/inspect_backup.sh",
    "M deploy/restore/lib.sh",
    "A deploy/restore/plain_contents.py",
    "M deploy/restore/restore_ledger.py",
    "A deploy/restore/station_state.py",
    "A deploy/restore/whole_files.py",
    "M isadoraair/deploy_baseline.py",
    "M library/templates/library/_media_review.html",
    "A library/templates/library/_split_notice.html",
    "M library/templates/library/reconciliation.html",
    "M library/templates/library/reports.html",
    "M library/templates/library/track_detail.html",
    "M library/templates/library/track_split.html",
    "M library/templates/library/upload_history.html",
    "M library/urls.py",
    "M library/views.py",
    "M library/views_split.py",
    "M library/views_uploads.py",
    "A monitoring/management/commands/check_restored_paths.py",
    "M updatecenter/presentation.py",
    "A updatecenter/templates/updatecenter/_backup_rows.html",
    "M updatecenter/templates/updatecenter/updates.html",
    "M updatecenter/urls.py",
    "M updatecenter/views.py",
}
RESTARTS = ("isadoraair-gunicorn",)


def release_identity():
    commits = git("log", "--full-history", "--no-renames", "--diff-filter=A", "--format=%H",
                  "HEAD", "--", MANIFEST).splitlines()
    assert len(commits) == 1, f"{MANIFEST} introduction commits: {commits!r}"
    return commits[0]


class R0192ReleaseContractTests(SimpleTestCase):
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

    def test_history_is_linear_from_r0191_through_the_reviewed_commits(self):
        self.assertEqual(git("rev-parse", f"{R0191}^{{tree}}"), R0191_TREE)
        self.assertEqual(git("rev-parse", f"{REVIEWED[0]}^{{tree}}"), ACCEPTED_TREE)
        line = [self.release, *REVIEWED, R0191]
        self.assertEqual(git("rev-list", "--parents", f"{R0191}..{self.release}").splitlines(),
                         [f"{commit} {parent}" for commit, parent in zip(line, line[1:])])      # no merges: GitHub rule on main

    def test_the_release_is_the_reviewed_product_and_five_files(self):
        self.assertEqual(changes(REVIEWED[0], self.release), {f"A {path}" for path in RELEASE_FILES})
        self.assertEqual(changes(R0191, self.release, ".", ":!docs", ":!*.md", ":(exclude,glob)**/tests/**", f":!{MANIFEST}"), PRODUCT)

    def test_chain_identifies_r0192_only_at_introduction(self):
        for chain in (self.chain, trusted_release.load_chain(repository(), self.release)):
            self.assertEqual([entry.manifest.release_id for entry in chain], [f"r{number:04d}" for number in range(1, 193)])
            self.assertEqual([(entry.manifest.release_id, entry.commit) for entry in chain[-2:]],
                             [("r0191", R0191), ("r0192", self.release)])
        self.assertEqual((installed_release_id(self.release), installed_release_id(R0191)), ("r0192", "r0191"))
        for commit in REVIEWED:
            self.assertIsNone(installed_release_id(commit), commit)
        self.assertEqual(changes(R0191, self.release, "deploy/releases", "deploy/migration_authorizations", "deploy/updater_attestations"),
                         {f"A {MANIFEST}"})

    def test_manifest_declares_one_restart_and_nothing_else(self):
        manifest = application_manifest.validate_manifest_dict(self.manifest, source_label=MANIFEST)
        self.assertEqual((manifest.release_id, manifest.previous_release_id, manifest.minimum_updater_protocol_version),
                         ("r0192", "r0191", 5))
        self.assertEqual(self.manifest["minimum_supported_release_id"], "r0191")
        self.assertEqual((tuple(manifest.migrations_required), manifest.migration_compatibility), ((), None))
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
            manifest, self.release, ROOT, planner.app_label_paths_for_checkout(ROOT), R0191,
        )), [])

    def test_trusted_plan_restarts_gunicorn_only_and_needs_no_manual_step(self):
        plans = [trusted_release.derive_plan(repo, self.release, R0191, "r0192", known_units=self.units) for repo in (self.repo, repository())]
        plan = plans[0]
        self.assertEqual(plan, plans[1])
        self.assertEqual((plan.installed_release_id, plan.installed_commit, plan.target_commit, plan.releases_in_plan),
                         ("r0191", R0191, self.release, ("r0192",)))
        self.assertEqual(plan.services_requiring_restart, RESTARTS)
        self.assertFalse(plan_restarts_engine(plan))
        self.assertEqual((tuple(plan.migrations_required), plan.migration_compatibility), ((), None))
        self.assertEqual(load_plan_authorizations(self.repo, self.release, plan), {})
        self.assertEqual(trusted_release.manual_blockers(plan, known_units=self.units), ())
        for field in (*base.EMPTY_FIELDS, *base.FALSE_FIELDS, "protected_runtime", "protected_runtime_transition"):
            self.assertFalse(getattr(plan, field), field)

    def test_an_older_station_is_told_to_install_r0191_first(self):
        with self.assertRaises(trusted_release.ReleaseError):
            trusted_release.derive_plan(self.repo, self.release, previous.R0190, "r0192", known_units=self.units)

    def test_protected_updater_units_static_and_dependencies_are_unchanged(self):
        """Generation 17 stays, so the recovery payload stays current."""
        for path in ("deploy/updater_runtime", "deploy/updater_attestations", "deploy/updater_bootstrap"):
            self.assertEqual(git("rev-parse", f"{self.release}:{path}"), git("rev-parse", f"{R0191}:{path}"), path)
        self.assertEqual(changes(R0191, self.release, "static", "deploy/*.service", "deploy/*.timer", "deploy/*.path", "deploy/*.conf",
                                 ":(glob)**/static/**", ":(glob)**/requirements*.txt", ":(glob)**/migrations/**"), set())

    def test_the_services_that_go_on_did_not_change(self):
        """The engine and the other services keep running; what changed in these folders is a command and a check of the restore."""
        self.assertEqual(changes(R0191, self.release, "active_messages", "aircheck", "monitoring", "rbds", "encoders", "isadoraair", "weather",
                                 "spoken", "production", "library/services", "library/models.py", "library/management", ":(exclude,glob)**/tests/**"),
                         {"M isadoraair/deploy_baseline.py", "A monitoring/management/commands/check_restored_paths.py"})

    def test_only_sshpass_is_added_to_the_packages_of_a_restored_machine(self):
        path = "deploy/packages-ubuntu-26.04.txt"

        def packages(commit):
            return {line.split("#")[0].strip() for line in raw(commit, path).decode().splitlines()} - {""}
        self.assertEqual((packages(self.release) - packages(R0191), packages(R0191) - packages(self.release)), ({"sshpass"}, set()))

    def test_release_documents_carry_the_contract(self):
        notes = " ".join(self.blob(NOTES).replace("**", "").split())
        for text in (R0191, "The audio engine is not restarted", "Migrations: none", "The recovery payload stays current", "Nobody stops or starts them",
                     "It enables and starts nothing", "is never overwritten", "Do not write a login into those units", "Archives must be kept private",
                     "Hardening of the older plain configuration copies", "one-command restore: no", "emulated machines without sound hardware",
                     "Recovery is forward only"):
            self.assertIn(text, notes, text)
        for station, path in GUIDES.items():
            with self.subTest(station=station):
                text_of = self.blob(path)
                guide = " ".join(text_of.replace("**", "").split())
                for text in (R0191, f"This guide is for {station} only", "needs its own authorization", "Without all four, stop",
                             "Do not stop the analyzer or the backup timer", "No upload is in progress", "Without a successful backup, stop",
                             "the recovery payload is not refreshed", "The engine's `MainPID` and `InvocationID` are unchanged", "back by themselves",
                             "Run Backup Now", "one-command restore: yes", "fetched back and verified", "No restore is made on the station",
                             "Do not split a Track only for this", "Never delete `analyzer.hold`", "Updates go forward only"):
                    self.assertIn(text, guide, text)
                self.assertNotRegex(text_of, r"systemctl (stop|start|restart|mask|disable) isadoraair-(analyze|backup|engine)")
                order = [text_of.index(text) for text in (
                    "## 1. Before", "tee ~/r0192-services-before.txt", "tee ~/r0192-units-before.txt", "## 2. Install", "## 3. Verify the update",
                    "sha256sum /opt/isadoraair/deploy/releases/r0192.json", "tee ~/r0192-services-after.txt", "tee ~/r0192-units-after.txt",
                    "## 4. Backup acceptance", "verify_backup_roundtrip.sh", "## 5. Station acceptance", "## 6. If something does not work")]
                self.assertEqual(order, sorted(order))
                for block in re.findall(r"```bash\n(.*?)```", text_of, re.S):
                    subprocess.run(["bash", "-n"], input=block, text=True, check=True)

    def test_what_the_guides_look_for_is_what_the_programs_print(self):
        backup, helper = self.blob("deploy/backup_isadoraair.sh"), self.blob("deploy/restore/station_state.py")
        self.assertIn('echo "  one-command restore: ${RECOVERY_BUNDLES_LINE}"', backup)
        for text in ("unit files and drop-ins", "not in the plain part: ", "encryption is not set up", "cannot be read: "):
            self.assertIn(text, helper)
        self.assertIn('\nSCRIPT_VERSION="3.5.0"', backup)
