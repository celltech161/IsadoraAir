"""Immutable Weather release contract and trusted plan from r0164."""

import json

from django.test import SimpleTestCase

from . import test_r0164_release as previous
from isadoraair_updater import release as trusted_release
from isadoraair_updater.migration_authorization import load_plan_authorizations
from library.services.engine_restart_safety import plan_restarts_engine
from monitoring.services.release_status import installed_release_id
from protected_bootstrap.policy import parse_policy_dict
from updatecenter import cross_check, manifest, planner


ROOT, git, repository = previous.ROOT, previous.git, previous.repository
R0164 = "af42bb9062288b5716bbbe23d78a5256a5c9805f"
ACCEPTED = "b426c64fb06624f242f8455e7dd21310472a0b1e"
INCIDENT = "c9f3f3fae652b6cf898c456a92304446d5c9de52"
COVERAGE = "1df3222a445dd04979a66789b1316ebe169fa1b2"
PROCEDURE = "89cd2514ed26630e931b5d48f18bb40cedaa9d3b"
MANIFEST = "deploy/releases/r0165.json"
RESTARTS = ("isadoraair-gunicorn", "isadoraair-engine")
PACKAGE = {MANIFEST, "docs/releases/r0165.md", "docs/releases/r0165_installation.md",
           "updatecenter/tests/test_r0165_release.py"}


class R0165ReleaseContractTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.repo = repository()
        cls.release, = git("log", "--full-history", "--no-renames", "--format=%H",
                           "HEAD", "--", MANIFEST).splitlines()
        cls.raw = json.loads(git("show", f"{cls.release}:{MANIFEST}"))
        cls.policy = parse_policy_dict(json.loads(git("show", f"{R0164}:{previous.RUNTIME_POLICY}")),
                                       label="generation 16")

    def test_linear_accepted_history_and_review_scope(self):
        history = (R0164, ACCEPTED, INCIDENT, COVERAGE, PROCEDURE, self.release)
        for parent, child in zip(history, history[1:]):
            self.assertEqual(git("rev-list", "-1", "--parents", child).split(), [child, parent])
        self.assertEqual(git("rev-parse", f"{R0164}^{{tree}}"), "ca70de57cb44337f3314cbcdf2aba934230d2808")
        self.assertEqual(git("rev-parse", f"{ACCEPTED}^{{tree}}"), "03459843ff8444926201d91445939ac695a65300")
        alert_tests = "weather/tests/test_wx_alert_publication.py"
        self.assertEqual(set(git("diff", "--name-only", ACCEPTED, INCIDENT).splitlines()),
                         {"weather/publication.py", alert_tests})
        self.assertEqual(git("diff", "--name-only", INCIDENT, COVERAGE), alert_tests)
        self.assertEqual(git("diff", "--name-only", COVERAGE, PROCEDURE), "docs/WEATHER_ALERT_COMBINED.md")
        self.assertEqual(set(git("diff", "--no-renames", "--name-status", PROCEDURE, self.release).splitlines()),
                         {f"A\t{path}" for path in PACKAGE})

    def test_chain_and_unchanged_protected_inventory(self):
        chain = trusted_release.load_chain(self.repo, self.release)
        self.assertEqual([item.manifest.release_id for item in chain], [f"r{i:04d}" for i in range(1, 166)])
        self.assertEqual(chain[-2].commit, R0164)
        self.assertEqual(chain[-1].commit, self.release)
        self.assertEqual(installed_release_id(self.release), "r0165")
        for interim in (ACCEPTED, INCIDENT, COVERAGE, PROCEDURE):
            self.assertIsNone(installed_release_id(interim))
        self.assertEqual(git("diff", "--name-only", R0164, self.release, "--", "deploy"), MANIFEST)
        self.assertEqual(git("diff", "--name-only", R0164, self.release, "--",
                             ":(glob)**/migrations/**", ":(glob)**/static/**", ":(glob)**/templates/**",
                             ":(glob)**/requirements*.txt", "isadoraair/settings.py", "isadoraair/static_generations.py",
                             "isadoraair/static_storage.py", "library/management/commands/prep_mitd_show.py"), "")
        descriptor = json.loads(git("show", f"{self.release}:deploy/updater_runtime/protected-runtime-descriptor.json"))
        self.assertEqual((descriptor["generation"], descriptor["manifest_protocol_version"]), (16, 5))
        self.assertEqual([self.policy.as_mapping()[f"{unit}.service"] for unit in RESTARTS], ["ENABLE_NOW"] * 2)

    def test_manifest_and_actual_predecessor_diff(self):
        release = manifest.validate_manifest_dict(self.raw, source_label=MANIFEST)
        self.assertEqual((release.release_id, release.previous_release_id, release.minimum_supported_release_id,
                          release.minimum_updater_protocol_version), ("r0165", "r0164", "r0164", 5))
        self.assertEqual((tuple(release.migrations_required), release.migration_compatibility), ((), None))
        self.assertEqual(tuple(release.services_requiring_restart), RESTARTS)
        for order in (planner.RESTART_ORDER, trusted_release.RESTART_ORDER):
            self.assertEqual(tuple(unit for unit in order if unit in RESTARTS), RESTARTS)
        for field in previous.base.EMPTY_FIELDS:
            self.assertEqual(self.raw[field], [], field)
        for field in previous.base.FALSE_FIELDS:
            self.assertIs(self.raw[field], False, field)
        self.assertIsNone(release.protected_runtime)
        self.assertIsNone(release.requirements_sha256)
        self.assertEqual(list(cross_check.cross_check_release(
            release, self.release, ROOT, planner.app_label_paths_for_checkout(ROOT), R0164,
        )), [])

    def test_trusted_plan_requires_engine_safety_and_exact_predecessor(self):
        units = trusted_release.resolve_known_managed_units(active_policy=self.policy)
        plan = trusted_release.derive_plan(self.repo, self.release, R0164, "r0165", known_units=units)
        self.assertEqual((plan.installed_release_id, plan.installed_commit, plan.target_commit, plan.releases_in_plan),
                         ("r0164", R0164, self.release, ("r0165",)))
        self.assertEqual(plan.services_requiring_restart, RESTARTS)
        self.assertTrue(plan_restarts_engine(plan))
        self.assertEqual((plan.migrations_required, plan.migration_compatibility), ((), None))
        self.assertEqual(load_plan_authorizations(self.repo, self.release, plan), {})
        self.assertEqual(trusted_release.manual_blockers(plan, known_units=units), ())
        for field in (*previous.base.EMPTY_FIELDS, *previous.base.FALSE_FIELDS,
                      "protected_runtime", "protected_runtime_transition"):
            self.assertFalse(getattr(plan, field), field)
        for invalid, reason in ((previous.R0163, "installed release is older than r0165 permits"),
                                (PROCEDURE, "live HEAD must exactly equal one independently resolved release commit")):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(trusted_release.ReleaseError, reason):
                trusted_release.derive_plan(self.repo, self.release, invalid, "r0165", known_units=units)
