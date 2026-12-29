"""The immutable r0158 release contract and its protected migration plan."""

import copy
import hashlib
import json
from pathlib import Path
import subprocess
from unittest.mock import Mock

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import SimpleTestCase, TransactionTestCase

from .phase_b_helpers import RUNTIME_ROOT  # noqa: F401
from isadoraair_updater import release as trusted_release
from isadoraair_updater.executor import ExecutionError, Executor, _strict_probe
from isadoraair_updater.migration_authorization import load_plan_authorizations
from isadoraair_updater.process import CommandRunner
from protected_bootstrap.policy import parse_policy_dict

from library.services.engine_restart_safety import plan_restarts_engine
from monitoring.services.release_status import installed_release_id
from updatecenter import cross_check, manifest as application_manifest, planner
from updatecenter.management.commands.updatecenter_probe import build_probe_payload, extract_manual_operations


ROOT = Path(__file__).resolve().parents[2]
R0157 = "729ed67f849389e52280978d6640cc50825d71b4"
R0156 = "57a21a31f7b377b7d2ed5e260c1c1eea2990d8c0"
IMPLEMENTATION = "80354009442db926e34ec172624d1f951a98b410"
IMPLEMENTATION_TREE = "5ef2f72b4b5ab6513056ed9c886d91ca5e009e8d"
MANIFEST = "deploy/releases/r0158.json"
RELEASE_FILES = {
    MANIFEST, "docs/releases/r0158.md", "docs/releases/r0158_installation.md",
    "updatecenter/tests/test_r0158_release.py",
}
RESTARTS = ("isadoraair-gunicorn", "isadoraair-spoken-render-worker", "isadoraair-rbds")
RECORDER = "isadoraair-manual-aircheck.service"
MIGRATION = "rbds.0015_alter_rbdsconfig_dynamic_ps_mode"
MIGRATION_PATH = "rbds/migrations/0015_alter_rbdsconfig_dynamic_ps_mode.py"
RBDS_BEFORE = ("rbds", "0014_add_long_ps_fields")
EMPTY_FIELDS = (
    "apt_packages_new", "systemd_units_changed", "systemd_units_new_required",
    "systemd_units_new_optional", "systemd_units_removed_or_renamed",
)
FALSE_FIELDS = (
    "manual_bootstrap_required", "python_requirements_changed", "collectstatic_required",
    "nginx_changed", "runtime_components_changed",
)


def git(*args):
    return subprocess.run(
        ["git", "--no-optional-locks", "-C", str(ROOT), *args],
        check=True, capture_output=True, text=True,
    ).stdout.strip()


def release_identity():
    identities = git("log", "--full-history", "--no-renames", "--diff-filter=A", "--format=%H",
                     "HEAD", "--", MANIFEST).splitlines()
    assert len(identities) == 1, f"{MANIFEST} introduction commits: {identities!r}"
    return identities[0]


def repository():
    common_dir = Path(git("rev-parse", "--path-format=absolute", "--git-common-dir"))
    return trusted_release.TrustedRepository(common_dir, "unused", "main", CommandRunner())


def active_policy():
    return parse_policy_dict(
        json.loads(git("show", f"{R0157}:deploy/updater_runtime/protected-policy.json")), label="generation 16",
    )


class R0158ReleaseContractTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.release = release_identity()
        cls.raw = git("show", f"{cls.release}:{MANIFEST}") + "\n"
        cls.manifest = json.loads(cls.raw)
        cls.repo = repository()
        cls.policy = active_policy()
        cls.units = trusted_release.resolve_known_managed_units(active_policy=cls.policy)
        cls.chain = trusted_release.load_chain(cls.repo, cls.release)

    def test_exact_implementation_and_metadata_only_release_ancestry(self):
        self.assertEqual(git("rev-list", "-1", "--parents", self.release).split(), [self.release, IMPLEMENTATION])
        self.assertEqual(git("rev-parse", f"{IMPLEMENTATION}^{{tree}}"), IMPLEMENTATION_TREE)
        self.assertEqual(git("merge-base", R0157, IMPLEMENTATION), R0157)
        self.assertEqual(git("rev-list", "--count", f"{R0157}..{IMPLEMENTATION}"), "15")
        self.assertEqual(git("rev-list", "--merges", f"{R0157}..{self.release}"), "")
        self.assertEqual(len(git("diff", "--name-only", R0157, IMPLEMENTATION).splitlines()), 60)
        self.assertEqual(set(git("diff", "--name-status", "--no-renames", IMPLEMENTATION,
                                 self.release).splitlines()), {f"A\t{path}" for path in RELEASE_FILES})

    def test_release_identity_and_all_historical_manifest_and_companion_blobs(self):
        self.assertEqual([entry.manifest.release_id for entry in self.chain],
                         [f"r{number:04d}" for number in range(1, 159)])
        self.assertEqual([(entry.manifest.release_id, entry.commit) for entry in self.chain[-2:]],
                         [("r0157", R0157), ("r0158", self.release)])
        self.assertEqual(installed_release_id(self.release), "r0158")
        self.assertIsNone(installed_release_id(IMPLEMENTATION))
        before = git("ls-tree", "-r", R0157, "--", "deploy/releases", "deploy/migration_authorizations").splitlines()
        after = git("ls-tree", "-r", self.release, "--", "deploy/releases",
                    "deploy/migration_authorizations").splitlines()
        self.assertEqual([entry for entry in after if not entry.endswith(f"\t{MANIFEST}")], before)

    def test_manifest_and_actual_changes(self):
        manifest = application_manifest.validate_manifest_dict(self.manifest, source_label=MANIFEST)
        self.assertEqual((manifest.release_id, manifest.previous_release_id, manifest.minimum_updater_protocol_version),
                         ("r0158", "r0157", 5))
        self.assertEqual(self.manifest["minimum_supported_release_id"], "r0157")
        self.assertEqual((tuple(manifest.migrations_required), manifest.migration_compatibility),
                         ((MIGRATION,), "additive"))
        self.assertEqual(tuple(manifest.services_requiring_restart), RESTARTS)
        self.assertEqual(RESTARTS, tuple(unit for unit in planner.RESTART_ORDER if unit in RESTARTS))
        self.assertEqual(RESTARTS, tuple(unit for unit in trusted_release.RESTART_ORDER if unit in RESTARTS))
        for field in EMPTY_FIELDS:
            self.assertEqual(self.manifest[field], [], field)
        for field in FALSE_FIELDS:
            self.assertIs(self.manifest[field], False, field)
        self.assertIsNone(manifest.protected_runtime)
        self.assertIsNone(manifest.requirements_sha256)
        self.assertEqual(self.raw, json.dumps(self.manifest, indent=2) + "\n")
        self.assertLessEqual(len(manifest.summary), 500)
        self.assertEqual(git("diff", "--name-status", R0157, self.release, "--", ":(glob)**/migrations/**"),
                         f"A\t{MIGRATION_PATH}")
        self.assertEqual(list(cross_check.cross_check_release(
            manifest, self.release, ROOT, planner.app_label_paths_for_checkout(ROOT), R0157,
        )), [])

    def test_unchanged_runtime_and_install_only_recorder_restart_refusal(self):
        self.assertEqual(git("diff", "--name-only", R0157, self.release, "--", "deploy/updater_runtime",
                             "deploy/updater_bootstrap", "deploy/updater_attestations", "requirements.txt",
                             "deploy/*.service", "deploy/*.timer", "deploy/*.socket", "deploy/isadoraair.nginx",
                             ":(glob)**/static/**", "isadoraair/settings.py", "isadoraair/static_storage.py"), "")
        descriptor = json.loads(git("show", f"{self.release}:deploy/updater_runtime/protected-runtime-descriptor.json"))
        self.assertEqual(descriptor["generation"], 16)
        self.assertEqual(self.policy.as_mapping()[RECORDER], "INSTALL_ONLY")
        with self.assertRaises(trusted_release.ReleaseError):
            trusted_release.parse_manifest(dict(self.manifest, services_requiring_restart=[
                *RESTARTS, "isadoraair-manual-aircheck",
            ]), label=MANIFEST)

    def test_exact_trusted_plan_from_r0157_and_unsupported_predecessor(self):
        plan = trusted_release.derive_plan(self.repo, self.release, R0157, "r0158", known_units=self.units)
        self.assertEqual((plan.installed_release_id, plan.installed_commit, plan.target_release_id, plan.target_commit,
                          plan.releases_in_plan), ("r0157", R0157, "r0158", self.release, ("r0158",)))
        self.assertEqual((plan.migrations_required, plan.migration_compatibility), ((MIGRATION,), "additive"))
        self.assertEqual(plan.services_requiring_restart, RESTARTS)
        self.assertFalse(plan_restarts_engine(plan))
        self.assertEqual(trusted_release.manual_blockers(plan, known_units=self.units), ())
        self.assertEqual(load_plan_authorizations(self.repo, self.release, plan), {})
        for field in (*EMPTY_FIELDS, *FALSE_FIELDS, "protected_runtime", "protected_runtime_transition"):
            self.assertFalse(getattr(plan, field), field)
        with self.assertRaisesRegex(trusted_release.ReleaseError, "installed release is older than r0158 permits"):
            trusted_release.derive_plan(self.repo, self.release, R0156, "r0158", known_units=self.units)


def as_released(payload, release):
    """The probe as this release's own tree would answer: without the migrations that later releases added, which rolling
    the database back has unapplied as well."""
    known = {f"{path.split('/')[-3]}.{path.split('/')[-1][:-3]}"
             for path in git("ls-tree", "-r", "--name-only", release).splitlines() if "/migrations/" in path and path.endswith(".py")}

    def existed(ref):
        return ref in known or ref.split(".")[0] in {"admin", "auth", "contenttypes", "sessions"}
    plan = [entry for entry in payload["plan"] if existed(entry["ref"])]
    return {**payload, "plan": plan, "manual_operations": extract_manual_operations(plan),
            "applied": [ref for ref in payload["applied"] if existed(ref)],
            "nodes": {ref: parents for ref, parents in payload["nodes"].items() if existed(ref)}}


class R0158MigrationContractTests(TransactionTestCase):
    def test_applied_r0157_schema_has_only_the_additive_rbds_operation_and_preserves_selection(self):
        release = release_identity()
        repo = repository()
        units = trusted_release.resolve_known_managed_units(active_policy=active_policy())
        plan = trusted_release.derive_plan(repo, release, R0157, "r0158", known_units=units)
        migrations = MigrationExecutor(connection)
        leaves = migrations.loader.graph.leaf_nodes()
        try:
            migrations.migrate([RBDS_BEFORE])
            before = migrations.loader.project_state([RBDS_BEFORE]).apps.get_model("rbds", "RBDSConfig")
            row, _ = before.objects.update_or_create(pk=1, defaults={"dynamic_ps_mode": 3})
            raw = as_released(build_probe_payload(release_id="r0158", target_commit=release), release)
            payload = _strict_probe(json.dumps(raw).encode(), review_context=True)
            self.assertEqual(payload["manifest_sha256"], hashlib.sha256((ROOT / MANIFEST).read_bytes()).hexdigest())
            entry, = payload["plan"]
            operation, = entry["operations"]
            self.assertEqual((entry["ref"], operation["operation"], operation["classification"]),
                             (MIGRATION, "AlterField", "additive"))
            self.assertEqual(payload["manual_operations"], [])
            current = {"nodes": {ref: parents for ref, parents in payload["nodes"].items() if ref != MIGRATION}}
            verifier = Executor.__new__(Executor)
            verifier.repository = repo
            verifier.approval_store = Mock()
            verifier.approval_store.find.return_value = None
            self.assertEqual(verifier._validate_target_schema(
                plan, payload, current, "r0158-fixture", migration_already_started=False, trusted_tip=release,
            ), (MIGRATION,))
            self.assertEqual(verifier.last_authorization_source, "not_required")
            verifier.approval_store.find.assert_not_called()

            manual = copy.deepcopy(payload)
            manual["plan"][0]["operations"][0]["classification"] = "manual"
            manual["manual_operations"] = extract_manual_operations(manual["plan"])
            with self.assertRaises(ExecutionError) as blocked:
                verifier._validate_target_schema(
                    plan, manual, current, "r0158-fixture", migration_already_started=False, trusted_tip=release,
                )
            self.assertEqual(blocked.exception.classification, "MIGRATION_OPERATION_MANUAL")
            self.assertTrue(blocked.exception.manual)

            migrated = MigrationExecutor(connection).migrate(leaves)
            after = migrated.apps.get_model("rbds", "RBDSConfig")
            self.assertEqual(after.objects.get(pk=row.pk).dynamic_ps_mode, 3)
            final = build_probe_payload(release_id="r0158", target_commit=release)
            self.assertIn(MIGRATION, final["applied"])
            self.assertEqual(final["plan"], [])
        finally:
            MigrationExecutor(connection).migrate(leaves)
