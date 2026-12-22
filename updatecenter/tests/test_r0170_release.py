"""Immutable r0170 release contract: general maintenance (Weather Health, publication reports), from r0169."""

import ast
import json

from django.test import SimpleTestCase

from . import test_r0169_release as previous
from isadoraair_updater import release as trusted_release
from isadoraair_updater.migration_authorization import load_plan_authorizations

from library.services.engine_restart_safety import plan_restarts_engine
from monitoring.services.release_status import installed_release_id
from updatecenter import cross_check, manifest as application_manifest, planner


ROOT, git, repository, base = previous.ROOT, previous.git, previous.repository, previous.base
# The r0169 release commit (published main, what both stations run).
R0169 = "180aba156d4819e05b16e245bfcc89e4af35e71a"
R0169_TREE = "f8a2cfb8369ed750dd03d153ecde16f811221430"
# The independently accepted engineering candidate: the release commit's parent.
ACCEPTED = "a4af9e48e4c8d8987205d6d3af5c41db156ffafc"
ACCEPTED_TREE = "7b7a63ecc6522b4ea518276497da4b55f99ff041"
ENGINEERING_FILES = {
    "weather/diagnostics.py", "library/services/media_publication.py",
    "docs/WEATHER_ALERT_COMBINED.md", "docs/maintenance_r0170/REVIEW_HANDOFF.md",
    "library/tests/test_media_publication.py", "monitoring/tests/test_weather_alert_preparation_r0170.py",
    "weather/tests/test_wx_alert_coordination.py", "weather/tests/test_wx_alert_requirement.py",
}
MANIFEST = "deploy/releases/r0170.json"
RELEASE_FILES = {
    MANIFEST, "docs/releases/r0170.md", "docs/releases/r0170_installation.md",
    "updatecenter/tests/test_r0170_release.py",
}
RESTARTS = ("isadoraair-gunicorn", "isadoraair-monitoring")
NOT_RESTARTED = ("isadoraair-engine", "isadoraair-rbds", "isadoraair-encoders", "isadoraair-manual-aircheck",
                 "isadoraair-spoken-render-worker", "isadoraair-active-message-worker")
# media_publication.py is loaded by services that are not restarted. Only its reporting changed, which runs in
# publish_media and the analysis timer: new processes.
PUBLICATION = "library/services/media_publication.py"
CHANGED_REPORTING = {"failure_facts", "report_failure", "_alert"}


def release_identity():
    commits = git("log", "--full-history", "--no-renames", "--diff-filter=A", "--format=%H",
                  "HEAD", "--", MANIFEST).splitlines()
    assert len(commits) == 1, f"{MANIFEST} introduction commits: {commits!r}"
    return commits[0]


class R0170ReleaseContractTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.release = release_identity()
        cls.raw = git("show", f"{cls.release}:{MANIFEST}") + "\n"
        cls.manifest = json.loads(cls.raw)
        cls.repo = repository()
        cls.policy = previous.previous.previous.active_policy()
        cls.units = trusted_release.resolve_known_managed_units(active_policy=cls.policy)
        cls.chain = trusted_release.load_chain(cls.repo, cls.release)

    def blob(self, path):
        return git("show", f"{self.release}:{path}")

    def test_history_is_linear_from_r0169_through_the_accepted_candidate(self):
        self.assertEqual(git("rev-list", "-1", "--parents", self.release).split(), [self.release, ACCEPTED])
        for commit, tree in ((R0169, R0169_TREE), (ACCEPTED, ACCEPTED_TREE)):
            self.assertEqual(git("rev-parse", f"{commit}^{{tree}}"), tree, commit)
        self.assertEqual(git("rev-list", "--merges", f"{R0169}..{self.release}"), "")      # GitHub rule on main
        self.assertEqual(git("rev-list", "--count", f"{R0169}..{self.release}"), "4")
        self.assertEqual(set(git("diff", "--name-only", R0169, ACCEPTED).splitlines()), ENGINEERING_FILES)

    def test_the_release_adds_only_its_four_files_to_the_accepted_candidate(self):
        self.assertEqual(set(git("diff", "--name-status", "--no-renames", ACCEPTED, self.release).splitlines()),
                         {f"A\t{path}" for path in RELEASE_FILES})

    def test_chain_identifies_r0170_only_at_introduction(self):
        self.assertEqual([entry.manifest.release_id for entry in self.chain],
                         [f"r{number:04d}" for number in range(1, 171)])
        self.assertEqual([(entry.manifest.release_id, entry.commit) for entry in self.chain[-2:]],
                         [("r0169", R0169), ("r0170", self.release)])
        self.assertEqual(installed_release_id(self.release), "r0170")
        self.assertEqual(installed_release_id(R0169), "r0169")
        self.assertIsNone(installed_release_id(ACCEPTED))
        paths = ("deploy/releases", "deploy/migration_authorizations")
        before = git("ls-tree", "-r", R0169, "--", *paths).splitlines()
        after = git("ls-tree", "-r", self.release, "--", *paths).splitlines()
        self.assertEqual([line for line in after if line.partition("\t")[2] not in RELEASE_FILES], before)

    def test_manifest_declares_two_restarts_and_nothing_else(self):
        manifest = application_manifest.validate_manifest_dict(self.manifest, source_label=MANIFEST)
        self.assertEqual((manifest.release_id, manifest.previous_release_id, manifest.minimum_updater_protocol_version),
                         ("r0170", "r0169", 5))
        self.assertEqual(self.manifest["minimum_supported_release_id"], "r0169")
        self.assertEqual(tuple(manifest.migrations_required), ())
        self.assertEqual(tuple(manifest.services_requiring_restart), RESTARTS)
        for order in (planner.RESTART_ORDER, trusted_release.RESTART_ORDER):
            self.assertEqual(tuple(unit for unit in order if unit in RESTARTS), RESTARTS)
        for field in base.EMPTY_FIELDS:
            self.assertEqual(self.manifest[field], [], field)
        for field in base.FALSE_FIELDS:
            self.assertIs(self.manifest[field], False, field)       # includes collectstatic_required
        self.assertIsNone(manifest.protected_runtime)
        self.assertIsNone(manifest.requirements_sha256)
        self.assertLessEqual(len(self.manifest["summary"]), 500)
        self.assertEqual(self.raw, json.dumps(self.manifest, indent=2) + "\n")
        self.assertEqual(git("diff", "--name-only", R0169, self.release, "--", ":(glob)**/migrations/**",
                             ":(glob)**/models.py"), "")
        self.assertEqual(list(cross_check.cross_check_release(
            manifest, self.release, ROOT, planner.app_label_paths_for_checkout(ROOT), R0169,
        )), [])

    def test_trusted_plan_does_not_restart_the_engine_and_needs_no_manual_step(self):
        plan = trusted_release.derive_plan(self.repo, self.release, R0169, "r0170", known_units=self.units)
        self.assertEqual((plan.installed_release_id, plan.installed_commit, plan.target_commit, plan.releases_in_plan),
                         ("r0169", R0169, self.release, ("r0170",)))
        self.assertEqual(plan.services_requiring_restart, RESTARTS)
        self.assertFalse(plan_restarts_engine(plan))                  # no engine restart, so no restart-safety gate
        self.assertEqual(plan.migrations_required, ())
        self.assertEqual(load_plan_authorizations(self.repo, self.release, plan), {})
        self.assertEqual(trusted_release.manual_blockers(plan, known_units=self.units), ())
        for field in (*base.EMPTY_FIELDS, *base.FALSE_FIELDS, "protected_runtime", "protected_runtime_transition"):
            self.assertFalse(getattr(plan, field), field)

    def test_no_static_dependency_unit_nginx_or_protected_runtime_change(self):
        self.assertEqual(git("diff", "--name-only", R0169, self.release, "--", ":(glob)**/static/**", "static",
                             ":(glob)**/requirements*.txt", "isadoraair/runtime_requirements.py",
                             "isadoraair/settings.py", "deploy/updater_runtime", "deploy/updater_bootstrap",
                             "deploy/updater_attestations", "deploy/*.service", "deploy/*.timer", "deploy/*.socket",
                             "deploy/isadoraair.nginx", "deploy/isadoraair-locations.conf",
                             ":(glob)updatecenter/*.py", "isadoraair_updater", "protected_bootstrap"), "")
        descriptor = json.loads(self.blob("deploy/updater_runtime/protected-runtime-descriptor.json"))
        self.assertEqual((descriptor["generation"], descriptor["manifest_protocol_version"]), (16, 5))
        self.assertEqual(git("rev-parse", f"{self.release}:deploy/updater_runtime"),
                         git("rev-parse", f"{R0169}:deploy/updater_runtime"))
        policy = self.policy.as_mapping()
        self.assertEqual([policy[f"{unit}.service"] for unit in RESTARTS], ["ENABLE_NOW"] * 2)

    def test_what_running_services_keep_loaded_is_unchanged(self):
        for unit in NOT_RESTARTED:
            self.assertNotIn(unit, self.manifest["services_requiring_restart"])
        product = {path for path in git("diff", "--name-only", R0169, self.release).splitlines()
                   if path.endswith(".py") and "/tests/" not in path}
        self.assertEqual(product, {"weather/diagnostics.py", PUBLICATION})

        def parts(commit):
            tree = ast.parse(git("show", f"{commit}:{PUBLICATION}"))
            named = {node.name: ast.dump(node) for node in tree.body if hasattr(node, "name")}
            return named, [ast.dump(node) for node in tree.body if not hasattr(node, "name")]
        (before, before_rest), (after, after_rest) = parts(R0169), parts(self.release)
        self.assertEqual({name for name in before.keys() | after.keys() if before.get(name) != after.get(name)},
                         CHANGED_REPORTING)
        self.assertEqual(before_rest, after_rest)
        # Nothing outside the module calls the changed reporting, except the delivery command.
        callers = git("grep", "-lE", r"\b(failure_facts|_alert)\(|media_publication\.report_failure", self.release, "--",
                      "library", "weather", "aircheck", "active_messages").replace(f"{self.release}:", "").splitlines()
        callers = {path for path in callers if "/tests/" not in path
                   and "media_publication" in self.blob(path) and path != PUBLICATION}
        self.assertEqual(callers, {"library/management/commands/publish_media.py"})

    def test_global_analysis_default_and_encoder_format_are_unchanged(self):
        for commit in (R0169, self.release):
            settings = git("show", f"{commit}:isadoraair/settings.py").splitlines()
            self.assertIn('TRACK_ANALYSIS_BACKEND = config("TRACK_ANALYSIS_BACKEND", default="legacy")', settings)
            self.assertIn("ENCODER_CONFIG_FORMAT_VERSION = 8",
                          git("show", f"{commit}:encoders/services/lkg.py").splitlines(), commit)

    def test_release_documents_carry_the_contract_and_the_qualification(self):
        notes = " ".join(self.blob("docs/releases/r0170.md").replace("**", "").split())
        runbook = " ".join(self.blob("docs/releases/r0170_installation.md").replace("**", "").split())
        for text in (notes, runbook):
            self.assertIn(R0169, text)
            self.assertIn("does not restart the audio engine", text)
            self.assertIn("WRJE", text)
        self.assertIn("test_places_are_named_while_they_fit_then_counted_never_cut_or_dropped", notes)
        self.assertIn("fails in the same way on r0169", notes)
        for text in ("Do not create artificial alerts", "global analysis backend", "category overrides",
                     "One complete natural reminder cycle", "Updates go forward only", "needs its own authorization"):
            self.assertIn(text, runbook, text)
