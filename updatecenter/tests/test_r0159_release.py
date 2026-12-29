"""Immutable r0159 release contract and guarded installation checks."""

import copy
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import SimpleTestCase, TestCase, TransactionTestCase

from . import test_r0158_release as previous
from isadoraair_updater import release as trusted_release
from isadoraair_updater.executor import ExecutionError, Executor, _strict_probe
from isadoraair_updater.migration_authorization import load_plan_authorizations
from protected_bootstrap.policy import parse_policy_dict

from library.services.engine_restart_safety import plan_restarts_engine
from monitoring.services.release_status import installed_release_id
from updatecenter import cross_check, manifest as application_manifest, planner
from updatecenter.management.commands.updatecenter_probe import build_probe_payload, extract_manual_operations


ROOT, git, repository = previous.ROOT, previous.git, previous.repository
R0158 = "b0f6e82fdfc832b58f7853f4c1e416cbb685b679"
R0158_TREE = "95a09c665f31a0fb7ac97b0e00bb153f5b486d61"
IMPLEMENTATION = "d3fb41e2b92989a3b5b6b0fd4229bcfc5cf052f7"
IMPLEMENTATION_TREE = "43fdf10ce276bdf2acd5349fa3e050a99730ce53"
MANIFEST = "deploy/releases/r0159.json"
RELEASE_FILES = {
    MANIFEST, "docs/releases/r0159.md", "docs/releases/r0159_installation.md",
    "updatecenter/tests/test_r0159_release.py",
}
MIGRATIONS = ("library.0106_playouttransportconfig_fade_stop_recovery", "rbds.0016_rename_dynamic_ps_mode_4")
BASELINE_MIGRATIONS = (("library", "0105_logitem_playback_reclaimed_at"),
                       ("rbds", "0015_alter_rbdsconfig_dynamic_ps_mode"))
RESTARTS = ("isadoraair-gunicorn", "isadoraair-engine")
RECORDER = "isadoraair-manual-aircheck.service"
RUNTIME_POLICY = "deploy/updater_runtime/protected-policy.json"


def release_identity():
    commits = git("log", "--full-history", "--no-renames", "--diff-filter=A", "--format=%H",
                  "HEAD", "--", MANIFEST).splitlines()
    assert len(commits) == 1, f"{MANIFEST} introduction commits: {commits!r}"
    return commits[0]


def active_policy():
    return parse_policy_dict(json.loads(git("show", f"{R0158}:{RUNTIME_POLICY}")), label="generation 16")


class R0159ReleaseContractTests(SimpleTestCase):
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

    def test_release_is_the_direct_metadata_only_child_of_the_accepted_tree(self):
        self.assertEqual(git("rev-list", "-1", "--parents", self.release).split(), [self.release, IMPLEMENTATION])
        self.assertEqual(git("rev-parse", f"{R0158}^{{tree}}"), R0158_TREE)
        self.assertEqual(git("rev-parse", f"{IMPLEMENTATION}^{{tree}}"), IMPLEMENTATION_TREE)
        self.assertEqual(git("merge-base", R0158, IMPLEMENTATION), R0158)
        self.assertEqual(git("rev-list", "--count", f"{R0158}..{IMPLEMENTATION}"), "17")
        self.assertEqual(git("rev-list", "--count", f"{R0158}..{self.release}"), "18")
        self.assertEqual(git("rev-list", "--merges", f"{R0158}..{self.release}"), "")
        self.assertEqual(len(git("diff", "--name-only", R0158, IMPLEMENTATION).splitlines()), 31)
        self.assertEqual(set(git("diff", "--name-status", "--no-renames", IMPLEMENTATION,
                                 self.release).splitlines()), {f"A\t{path}" for path in RELEASE_FILES})

    def test_chain_identifies_r0159_only_at_introduction_and_preserves_historical_blobs(self):
        self.assertEqual([entry.manifest.release_id for entry in self.chain],
                         [f"r{number:04d}" for number in range(1, 160)])
        self.assertEqual([(entry.manifest.release_id, entry.commit) for entry in self.chain[-2:]],
                         [("r0158", R0158), ("r0159", self.release)])
        self.assertEqual(installed_release_id(self.release), "r0159")
        self.assertEqual(installed_release_id(R0158), "r0158")
        self.assertIsNone(installed_release_id(IMPLEMENTATION))
        paths = ("deploy/releases", "deploy/migration_authorizations", "docs/releases")
        before = git("ls-tree", "-r", R0158, "--", *paths).splitlines()
        after = git("ls-tree", "-r", self.release, "--", *paths).splitlines()
        self.assertEqual([line for line in after if line.partition("\t")[2] not in RELEASE_FILES], before)

    def test_manifest_matches_migrations_and_restart_order(self):
        manifest = application_manifest.validate_manifest_dict(self.manifest, source_label=MANIFEST)
        self.assertEqual((manifest.release_id, manifest.previous_release_id, manifest.minimum_updater_protocol_version),
                         ("r0159", "r0158", 5))
        self.assertEqual(self.manifest["minimum_supported_release_id"], "r0158")
        self.assertEqual((tuple(manifest.migrations_required), manifest.migration_compatibility),
                         (MIGRATIONS, "additive"))
        self.assertEqual(tuple(manifest.services_requiring_restart), RESTARTS)
        for order in (planner.RESTART_ORDER, trusted_release.RESTART_ORDER):
            self.assertEqual(tuple(unit for unit in order if unit in RESTARTS), RESTARTS)
        for field in previous.EMPTY_FIELDS:
            self.assertEqual(self.manifest[field], [], field)
        for field in previous.FALSE_FIELDS:
            self.assertIs(self.manifest[field], False, field)
        self.assertIsNone(manifest.protected_runtime)
        self.assertIsNone(manifest.requirements_sha256)
        self.assertEqual(self.raw, json.dumps(self.manifest, indent=2) + "\n")
        self.assertEqual(git("diff", "--name-status", R0158, self.release, "--", ":(glob)**/migrations/**"),
                         "\n".join(f"A\t{app}/migrations/{name}.py"
                                   for app, name in (ref.split(".", 1) for ref in MIGRATIONS)))
        self.assertEqual(list(cross_check.cross_check_release(
            manifest, self.release, ROOT, planner.app_label_paths_for_checkout(ROOT), R0158,
        )), [])

    def test_protected_units_runtime_and_source_asset_contract(self):
        self.assertEqual(git("diff", "--name-only", R0158, self.release, "--", "deploy/updater_runtime",
                             "deploy/updater_bootstrap", "deploy/updater_attestations", "requirements.txt",
                             "deploy/*.service", "deploy/*.timer", "deploy/*.socket", "deploy/isadoraair.nginx",
                             ":(glob)**/static/**", "isadoraair/settings.py", "isadoraair/static_storage.py",
                             "isadoraair/static_generations.py", "isadoraair/wsgi.py"), "")
        descriptor = json.loads(git("show", f"{self.release}:deploy/updater_runtime/protected-runtime-descriptor.json"))
        self.assertEqual((descriptor["generation"], descriptor["manifest_protocol_version"]), (16, 5))
        policy = self.policy.as_mapping()
        self.assertEqual(policy[RECORDER], "INSTALL_ONLY")
        self.assertEqual([policy[f"{unit}.service"] for unit in RESTARTS], ["ENABLE_NOW", "ENABLE_NOW"])
        with self.assertRaises(trusted_release.ReleaseError):
            trusted_release.parse_manifest(dict(self.manifest, services_requiring_restart=[
                *RESTARTS, "isadoraair-manual-aircheck",
            ]), label=MANIFEST)

    def test_trusted_plan_requires_restart_gate_and_exact_supported_predecessor(self):
        plan = trusted_release.derive_plan(self.repo, self.release, R0158, "r0159", known_units=self.units)
        self.assertEqual((plan.installed_release_id, plan.installed_commit, plan.target_release_id, plan.target_commit,
                          plan.releases_in_plan), ("r0158", R0158, "r0159", self.release, ("r0159",)))
        self.assertEqual((plan.migrations_required, plan.migration_compatibility), (MIGRATIONS, "additive"))
        self.assertEqual(plan.services_requiring_restart, RESTARTS)
        self.assertTrue(plan_restarts_engine(plan))
        self.assertEqual(trusted_release.manual_blockers(plan, known_units=self.units), ())
        self.assertEqual(load_plan_authorizations(self.repo, self.release, plan), {})
        for field in (*previous.EMPTY_FIELDS, *previous.FALSE_FIELDS, "protected_runtime", "protected_runtime_transition"):
            self.assertFalse(getattr(plan, field), field)
        for invalid, message in (
            (previous.R0157, "installed release is older than r0159 permits"),
            (IMPLEMENTATION, "live HEAD must exactly equal one independently resolved release commit"),
        ):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(trusted_release.ReleaseError, message):
                trusted_release.derive_plan(self.repo, self.release, invalid, "r0159", known_units=self.units)


class R0159MigrationContractTests(TransactionTestCase):
    def test_protected_probe_classifies_applies_and_preserves_the_r0158_state(self):
        release = release_identity()
        repo = repository()
        units = trusted_release.resolve_known_managed_units(active_policy=active_policy())
        plan = trusted_release.derive_plan(repo, release, R0158, "r0159", known_units=units)
        executor = MigrationExecutor(connection)
        leaves = executor.loader.graph.leaf_nodes()
        baseline = list(BASELINE_MIGRATIONS)             # and whatever later releases built on these two goes with them
        try:
            executor.migrate(baseline)
            apps = executor.loader.project_state(baseline).apps
            apps.get_model("library", "PlayoutTransportConfig").objects.update_or_create(pk=1, defaults={
                "start_next_fade_ms": 3000, "start_next_releases_manual": True,
            })
            apps.get_model("rbds", "RBDSConfig").objects.update_or_create(pk=1, defaults={"dynamic_ps_mode": 4})
            raw = previous.as_released(build_probe_payload(release_id="r0159", target_commit=release), release)
            probe = _strict_probe(json.dumps(raw).encode(), review_context=True)
            self.assertEqual(probe["manifest_sha256"], hashlib.sha256((ROOT / MANIFEST).read_bytes()).hexdigest())
            self.assertEqual(tuple(entry["ref"] for entry in probe["plan"]), MIGRATIONS)
            for entry, expected in zip(probe["plan"], (["AddField"] * 3, ["AlterField"]), strict=True):
                self.assertEqual([operation["operation"] for operation in entry["operations"]], expected)
                self.assertTrue(all(operation["classification"] == "additive" for operation in entry["operations"]))
            self.assertEqual(probe["manual_operations"], [])
            self.assertEqual(probe["conflicts"], {})
            current = {"nodes": {ref: parents for ref, parents in probe["nodes"].items() if ref not in MIGRATIONS}}
            verifier = Executor.__new__(Executor)
            verifier.repository = repo
            verifier.approval_store = Mock()
            verifier.approval_store.find.return_value = None
            self.assertEqual(verifier._validate_target_schema(
                plan, probe, current, "r0159-fixture", migration_already_started=False, trusted_tip=release,
            ), MIGRATIONS)
            self.assertEqual(verifier.last_authorization_source, "not_required")
            verifier.approval_store.find.assert_not_called()

            manual = copy.deepcopy(probe)
            manual["plan"][0]["operations"][0]["classification"] = "manual"
            manual["manual_operations"] = extract_manual_operations(manual["plan"])
            with self.assertRaises(ExecutionError) as blocked:
                verifier._validate_target_schema(
                    plan, manual, current, "r0159-fixture", migration_already_started=False, trusted_tip=release,
                )
            self.assertEqual(blocked.exception.classification, "MIGRATION_OPERATION_MANUAL")
            self.assertTrue(blocked.exception.manual)

            migrated = MigrationExecutor(connection).migrate(leaves).apps
            transport = migrated.get_model("library", "PlayoutTransportConfig").objects.get(pk=1)
            rbds = migrated.get_model("rbds", "RBDSConfig").objects.get(pk=1)
            self.assertEqual((transport.start_next_fade_ms, transport.start_next_releases_manual,
                              rbds.dynamic_ps_mode), (3000, True, 4))
            self.assertEqual((transport.fade_stop_silence_enabled, transport.fade_stop_silence_timeout_s,
                              transport.fade_stop_silence_threshold_dbfs), (True, 30, -55))
            final = previous.as_released(build_probe_payload(release_id="r0159", target_commit=release), release)
            self.assertEqual(final["plan"], [])
            self.assertEqual(final["applied"], sorted(probe["applied"] + list(MIGRATIONS)))
        finally:
            MigrationExecutor(connection).migrate(leaves)


class R0159EngineHandoffTests(TestCase):
    def test_candidate_web_worker_preserves_start_next_during_engine_handoff(self):
        user = get_user_model().objects.create_superuser("release-engine-handoff", password="unused")
        self.client.force_login(user)
        start_next_url = "/api/engine/start-next/"
        legacy = {
            "client_request_id": "release-press-1", "engine_instance": "old-engine",
            "expected": {"live_decks": []},
        }
        fade = {**legacy, "action": "fade_to_stop"}
        state = {"timestamp": time.time(), "transport": "PLAYING",
                 "state_revision": {"instance": "old-engine", "seq": 1}}
        with TemporaryDirectory() as folder:
            state_path = Path(folder) / "engine-state.json"
            state_path.write_text(json.dumps(state))
            with patch("library.views.ENGINE_STATE_PATH", state_path), patch(
                "library.views.enqueue_engine_command",
            ) as enqueue:
                data = self.client.get("/api/engine/status/", secure=True).json()
                self.assertFalse(data["fade_to_stop"]["available"])
                self.assertNotIn("fade_to_stop_authority", data)
                response = self.client.post(start_next_url, fade, content_type="application/json", secure=True)
                self.assertEqual((response.status_code, response.json()["reason"]), (409, "engine_unavailable"))
                enqueue.assert_not_called()

                response = self.client.post(start_next_url, legacy, content_type="application/json", secure=True)
                self.assertEqual(response.status_code, 202)
                command = enqueue.call_args.args[0]
                self.assertEqual((command["command"], command["engine_instance"]), ("start_next", "old-engine"))
                self.assertNotIn("silence_recovery", command)
                enqueue.reset_mock()
                state.update(state_revision={"instance": "new-engine", "seq": 1},
                             fade_to_stop={"version": 1, "available": True})
                state_path.write_text(json.dumps(state))
                response = self.client.post(start_next_url, fade, content_type="application/json", secure=True)
                self.assertEqual((response.status_code, response.json()["reason"]), (409, "engine_restarted"))
                enqueue.assert_not_called()
