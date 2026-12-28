"""Immutable r0191 release contract: Update Center modernization and protected updater generation 17, from r0190."""

import base64
import contextlib
import hashlib
import io
import json
import re
import subprocess
import tempfile
from pathlib import Path

from django.test import SimpleTestCase, TestCase

from . import test_r0190_release as previous
from .test_r0167_release import active_policy
from deploy.updater_bootstrap.tools.protected_runtime_release import ReleaseAuthoringError, validate_descriptor_inventory
from isadoraair_updater import release as trusted_release
from isadoraair_updater.chain import SinglePassRepository
from isadoraair_updater.migration_authorization import load_plan_authorizations
from isadoraair_updater.process import CommandRunner
from protected_bootstrap.attestation import verify_ed25519

from library.services.engine_restart_safety import plan_restarts_engine
from monitoring.services.release_status import installed_release_id
from updatecenter import cross_check, manifest as application_manifest, planner


ROOT, git, repository, base = previous.ROOT, previous.git, previous.repository, previous.base
# The r0190 release commit (published main).
R0190 = "2044851560c2162b1b04db18affba3e5bf5fe58b"
R0190_TREE = "39c24e4b66b597c4ac245aeb41a441f5ebb6a230"
# The engineering commits, newest first. The first, the direct parent, is the accepted candidate.
REVIEWED = ("4e585feb27b3a88f3226bf6ce29d129e52ffca61",
            "3e7497bbc7a85b24378b9bffc79d76c9a215c15b",
            "11fbc01740b3da29290d698fb4f33f57eec0d8d4",
            "e11f83e406efd0460fdcf7fd93da79ae34ff019c",
            "8a9fe528a34a5c147b9946fe0fd9e9f1c4629ba0",
            "1b3c3da3a65cd84b7737d1d044037d11e31628ef",
            "41cfb048c1a068624ddb9ed65e8e90bcb8e25a31",
            "6197fb4a226da5f8073416901b51f76c8504f321",
            "210471aa7847f03be28110fdb4134e8c12669562",
            "bfb606633657fb2c855f28af2ff5c9bd1e3edb4b",
            "1444cce8aff610aa895ad058f848bf30d48f7433",
            "221b007755e5cad89534bcdc82f142edf67971b4",
            "eaf150b313a848fac0cae8d8fe21fd308e62eb1b",
            "3838299da2a228c6d6fd8a9998023a414b475a14",
            "457add5760c2a0471a739f3abc509bacd055613f",
            "86fde4321e4b1e84cf6ef7caafb24a70bc519ad0",
            "44a8f009376162f909966fe47395c4f3a4abb100",
            "9cab9aebf2ca3bc383a2d49d1e105832865fcce1",
            "d127e90cc19649932b87f0ef68692edab2e61bca")
ACCEPTED_TREE = "1b4beddc6dda83ce86eb79e1c1b5b8cf051aa3a2"
# What was signed, as accepted before the signature was made.
DESCRIPTOR_SHA256 = "91c79ad484a966bc0cad67e1633755521104a63a23dd668d9c8dd9c29ef014d5"
STATEMENT_SHA256 = "bb47f65ba58edb17e6063e7fd908223e8b0664363670ad1ef92880290ad40c3e"
SIGNATURE_SHA256 = "91bcf012f14f5daec93ffb349b0d7004215a91c3b8459bda60500f78d2da1cd9"
# The stations' trusted primary-release key (public). Its DER form has the fingerprint 1e2de11e...
PRIMARY_KEY_DER_SHA256 = "1e2de11e254dcc66406277f018d4b4fbf05a0896c6dfe7d47bccedbca8fec9cc"
PRIMARY_KEY = "MCowBQYDK2VwAyEAb12fFj7YHJYyrLrDLLNVtS7A+yYjCfOKWhSxHV+lAhg="
MANIFEST = "deploy/releases/r0191.json"
RUNTIME = "deploy/updater_runtime"
DESCRIPTOR = f"{RUNTIME}/protected-runtime-descriptor.json"
ATTESTATION = "deploy/updater_attestations/r0191-primary.json"
NOTES = "docs/releases/r0191.md"
PAYLOAD_GUIDE = "docs/releases/r0191_recovery_payload.md"
GUIDES = {station: f"docs/releases/r0191_installation_{station.lower()}.md" for station in ("KOGR", "WRJE")}
ADDED = {MANIFEST, ATTESTATION, NOTES, PAYLOAD_GUIDE, *GUIDES.values(), "updatecenter/tests/test_r0191_release.py"}
#: Every file outside documentation and tests that the accepted candidate changes from r0190.
PRODUCT = {
    "M deploy/backup_isadoraair.sh",
    "M deploy/updater_runtime/isadoraair_updater/__init__.py",
    "A deploy/updater_runtime/isadoraair_updater/analyzer.py",
    "A deploy/updater_runtime/isadoraair_updater/chain.py",
    "M deploy/updater_runtime/isadoraair_updater/daemon.py",
    "M deploy/updater_runtime/isadoraair_updater/executor.py",
    "M deploy/updater_runtime/isadoraair_updater/jobs.py",
    "M deploy/updater_runtime/isadoraair_updater/protocol.py",
    "M deploy/updater_runtime/isadoraair_updater/systemd.py",
    "M deploy/updater_runtime/protected_bootstrap/policy.py",
    "M deploy/updater_runtime/updaterd.py",
    "M library/management/commands/analyze_tracks.py",
    "M library/management/commands/publish_media.py",
    "M library/services/analysis_worker.py",
    "A library/services/analyzer_admission.py",
    "M library/services/media_publication.py",
    "M updatecenter/backend_client.py",
    "M updatecenter/git_adapter.py",
    "M updatecenter/job_service.py",
    "A updatecenter/presentation.py",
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


def raw(commit, path):
    return subprocess.run(["git", "-C", str(ROOT), "show", f"{commit}:{path}"], check=True, capture_output=True).stdout


def changes(old, new, *paths):
    return {line.replace("\t", " ") for line in
            git("diff", "--name-status", "--no-renames", old, new, "--", *paths).splitlines()}


class R0191ReleaseContractTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.release = release_identity()
        cls.raw = raw(cls.release, MANIFEST).decode()
        cls.manifest = json.loads(cls.raw)
        cls.repo = repository()
        cls.units = trusted_release.resolve_known_managed_units(active_policy=active_policy())    # generation 16 plans this update
        cls.chain = trusted_release.load_chain(cls.repo, cls.release)

    def blob(self, path):
        return raw(self.release, path).decode()

    def test_history_is_linear_from_r0190_through_the_accepted_commits(self):
        self.assertEqual(git("rev-parse", f"{R0190}^{{tree}}"), R0190_TREE)
        self.assertEqual(git("rev-parse", f"{REVIEWED[0]}^{{tree}}"), ACCEPTED_TREE)
        line = [self.release, *REVIEWED, R0190]
        self.assertEqual(git("rev-list", "--parents", f"{R0190}..{self.release}").splitlines(),
                         [f"{commit} {parent}" for commit, parent in zip(line, line[1:])])      # no merges: GitHub rule on main

    def test_the_release_is_the_accepted_product_the_signed_bundle_and_documents(self):
        self.assertEqual(changes(REVIEWED[0], self.release), {f"A {path}" for path in ADDED} | {f"M {DESCRIPTOR}"})
        self.assertEqual(changes(R0190, REVIEWED[0], ".", ":!docs", ":!*.md", ":(exclude,glob)**/tests/**"), PRODUCT)

    def test_chain_identifies_r0191_only_at_introduction(self):
        """The reader of generation 16, which installs this release, and the one of generation 17 see the same history."""
        single = SinglePassRepository(self.repo.path, "unused", "main", CommandRunner())
        for chain in (self.chain, trusted_release.load_chain(single, self.release)):
            self.assertEqual([entry.manifest.release_id for entry in chain], [f"r{number:04d}" for number in range(1, 192)])
            self.assertEqual([(entry.manifest.release_id, entry.commit) for entry in chain[-2:]],
                             [("r0190", R0190), ("r0191", self.release)])
        self.assertEqual((installed_release_id(self.release), installed_release_id(R0190)), ("r0191", "r0190"))
        for commit in REVIEWED:
            self.assertIsNone(installed_release_id(commit), commit)
        paths = ("deploy/releases", "deploy/migration_authorizations", "deploy/updater_attestations")
        self.assertEqual(changes(R0190, self.release, *paths), {f"A {MANIFEST}", f"A {ATTESTATION}"})

    def test_manifest_declares_generation_17_and_one_restart(self):
        manifest = application_manifest.validate_manifest_dict(self.manifest, source_label=MANIFEST)
        self.assertEqual((manifest.release_id, manifest.previous_release_id, manifest.minimum_updater_protocol_version),
                         ("r0191", "r0190", 5))
        self.assertEqual(self.manifest["minimum_supported_release_id"], "r0190")
        self.assertEqual((tuple(manifest.migrations_required), manifest.migration_compatibility), ((), None))
        self.assertEqual(tuple(manifest.services_requiring_restart), RESTARTS)
        for field in base.EMPTY_FIELDS:
            self.assertEqual(self.manifest[field], [], field)
        for field in base.FALSE_FIELDS:
            self.assertIs(self.manifest[field], False, field)       # includes collectstatic_required
        self.assertIsNone(manifest.requirements_sha256)
        self.assertEqual(self.manifest["protected_runtime"], {
            "generation": 17, "descriptor_path": DESCRIPTOR, "descriptor_sha256": DESCRIPTOR_SHA256,
            "minimum_bootstrap_protocol_version": 1, "runtime_version": 14, "manifest_protocol_version": 5,
            "supported_wire_protocols": [3, 4], "attestations": [ATTESTATION]})
        self.assertLessEqual(len(self.manifest["summary"]), 500)
        self.assertEqual(self.raw, json.dumps(self.manifest, indent=2) + "\n")
        self.assertEqual(list(cross_check.cross_check_release(
            manifest, self.release, ROOT, planner.app_label_paths_for_checkout(ROOT), R0190,
        )), [])

    def test_trusted_plan_restarts_gunicorn_only_and_needs_no_manual_step(self):
        plan = trusted_release.derive_plan(self.repo, self.release, R0190, "r0191", known_units=self.units)
        self.assertEqual((plan.installed_release_id, plan.installed_commit, plan.target_commit, plan.releases_in_plan),
                         ("r0190", R0190, self.release, ("r0191",)))
        self.assertEqual(plan.services_requiring_restart, RESTARTS)
        self.assertFalse(plan_restarts_engine(plan))
        self.assertEqual((tuple(plan.migrations_required), plan.migration_compatibility), ((), None))
        self.assertEqual(load_plan_authorizations(self.repo, self.release, plan), {})
        self.assertEqual(trusted_release.manual_blockers(plan, known_units=self.units), ())
        for field in (*base.EMPTY_FIELDS, *base.FALSE_FIELDS):
            self.assertFalse(getattr(plan, field), field)
        self.assertEqual((plan.protected_runtime.generation, plan.protected_runtime.descriptor_sha256), (17, DESCRIPTOR_SHA256))

    def test_an_older_station_is_told_to_install_r0190_first(self):
        with self.assertRaises(trusted_release.ReleaseError):
            trusted_release.derive_plan(self.repo, self.release, previous.R0189, "r0191", known_units=self.units)

    def test_what_was_signed_is_what_is_released(self):
        descriptor = raw(self.release, DESCRIPTOR)
        self.assertEqual(hashlib.sha256(descriptor).hexdigest(), DESCRIPTOR_SHA256)
        statement = (f"ISADORAAIR-PROTECTED-RUNTIME-V1\nrelease_id=r0191\nprevious_release_id=r0190\ngeneration=17\n"
                     f"descriptor_sha256={DESCRIPTOR_SHA256}\n").encode()
        self.assertEqual(hashlib.sha256(statement).hexdigest(), STATEMENT_SHA256)
        attestation = json.loads(raw(self.release, ATTESTATION))
        self.assertEqual((set(attestation), attestation["schema_version"], attestation["signer_id"]),
                         ({"schema_version", "signer_id", "signature_base64"}, 1, "primary-release"))
        signature = base64.b64decode(attestation["signature_base64"], validate=True)
        self.assertEqual((len(signature), hashlib.sha256(signature).hexdigest()), (64, SIGNATURE_SHA256))
        der = base64.b64decode(PRIMARY_KEY)
        self.assertEqual(hashlib.sha256(der).hexdigest(), PRIMARY_KEY_DER_SHA256)
        with tempfile.TemporaryDirectory() as folder:
            key = Path(folder) / "primary-release.pem"
            key.write_text(f"-----BEGIN PUBLIC KEY-----\n{PRIMARY_KEY}\n-----END PUBLIC KEY-----\n")

            def verified(signature, statement):
                return verify_ed25519(public_key_path=key, statement=statement, signature=signature).verified
            self.assertTrue(verified(signature, statement))
            for other in (statement.replace(b"r0190", b"r0189"), statement.replace(b"=17", b"=18"), statement[:-2] + b"0\n"):
                self.assertFalse(verified(signature, other), other)
            # r0152's signature, by the same key, does not carry over.
            earlier = json.loads(raw(self.release, "deploy/updater_attestations/r0152-primary.json"))["signature_base64"]
            self.assertFalse(verified(base64.b64decode(earlier), statement))

    def test_the_descriptor_is_exactly_the_accepted_runtime(self):
        """Every file as accepted; one altered, missing or added file, or an altered entry in the descriptor, is refused.
        Any other change of the descriptor changes its hash, which is what was signed."""
        descriptor = raw(self.release, DESCRIPTOR)
        with tempfile.TemporaryDirectory() as folder:
            runtime = Path(folder) / "runtime"
            for path in git("ls-tree", "-r", "--name-only", REVIEWED[0], "--", RUNTIME).splitlines():
                target = runtime / Path(path).relative_to(RUNTIME)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(raw(REVIEWED[0], path))
                target.chmod(0o644)
            for path in runtime.rglob("*"):
                if path.is_dir():
                    path.chmod(0o755)
            (runtime / "protected-runtime-descriptor.json").write_bytes(descriptor)
            facts = validate_descriptor_inventory(descriptor_bytes=descriptor, runtime_root=runtime)
            self.assertEqual((facts.generation, facts.runtime_version, len(facts.files)), (17, 14, 30))
            changed = runtime / "isadoraair_updater/daemon.py"
            good = changed.read_bytes()
            for bad in (good + b"#", None):
                changed.write_bytes(bad) if bad else changed.unlink()
                with self.assertRaises(ReleaseAuthoringError):
                    validate_descriptor_inventory(descriptor_bytes=descriptor, runtime_root=runtime)
            changed.write_bytes(good)
            changed.chmod(0o644)
            with self.assertRaises(ReleaseAuthoringError):
                validate_descriptor_inventory(descriptor_bytes=descriptor.replace(hashlib.sha256(good).hexdigest().encode(), b"0" * 64), runtime_root=runtime)
            (runtime / "isadoraair_updater/extra.py").write_text("")
            with self.assertRaises(ReleaseAuthoringError):
                validate_descriptor_inventory(descriptor_bytes=descriptor, runtime_root=runtime)

    def test_policy_supervisor_units_static_and_dependencies_are_unchanged(self):
        self.assertEqual(changes(R0190, self.release, f"{RUNTIME}/protected-policy.json", "deploy/updater_bootstrap", "static",
                                 "deploy/*.service", "deploy/*.timer", "deploy/*.path", ":(glob)**/static/**",
                                 ":(glob)**/requirements*.txt", ":(glob)**/migrations/**"), set())
        self.assertEqual(changes(R0190, self.release, "active_messages", "aircheck", "monitoring", "rbds", "encoders", "isadoraair",
                                 "weather", "spoken", "production", "library/services/engine.py", ":(exclude,glob)**/tests/**"), set())

    def test_release_documents_carry_the_contract(self):
        notes = " ".join(self.blob(NOTES).replace("**", "").split())
        for text in (R0190, DESCRIPTOR_SHA256, "backups wait until the recovery payload is refreshed", "The audio engine is not restarted",
                     "Migrations: none", "Nobody stops the analyzer's watcher, timer or service before an update any more", "at most 75 minutes",
                     "The page is r0190's until Gunicorn has restarted", "has no Cancel button", "accepted in place of a physical power cut",
                     "A drive or controller that loses data it has confirmed as written is not covered", "Recovery is forward only",
                     # carried forward
                     "three inherited disaster-recovery restore faults", "two Track Splitting corrections", "Pending manual operator actions",
                     "Managed `.path` units", "Python dependency updates", "recovery payload can be refreshed automatically"):
            self.assertIn(text, notes, text)
        [handoff] = re.findall(r"```bash\n(sudo /usr/bin/python3 -I -B -c .*?)\n```", self.blob("docs/engineering/r0191/GENERATION17.md"), re.S)
        for station, path in GUIDES.items():
            with self.subTest(station=station):
                text_of = self.blob(path)
                guide = " ".join(text_of.replace("**", "").split())
                for text in (R0190, DESCRIPTOR_SHA256, f"This guide is for {station} only", "needs its own authorization", "Without all four, stop",
                             "Do not stop the analyzer", "no backups", "Without a verified backup, stop",
                             "The analyzer keeps running; that is right", "shows no time and has no Cancel button",
                             "The engine's `MainPID` and `InvocationID` are unchanged", "The analyzer is back by itself",
                             "Duration of each step", "The job says Needs Attention", "part 4 ends the wait", "Refresh the recovery payload: required, today", "fetched back and verified",
                             "Never delete `analyzer.hold`", "Updates go forward only", "Do this only if both are true", "Escalate"):
                    self.assertIn(text, guide, text)
                self.assertIn(handoff, text_of)                                     # the tested command, unchanged
                self.assertNotRegex(text_of, r"systemctl (stop|start|restart|mask|disable) isadoraair-(analyze|backup|engine)")
                order = [text_of.index(text) for text in (
                    "verify_backup_roundtrip.sh", "tee ~/r0191-services-before.txt", "tee ~/r0191-units-before.txt", "## 2. Install",
                    "## 3. Verify the update", "tee ~/r0191-services-after.txt", "tee ~/r0191-units-after.txt",
                    "## 4. Refresh the recovery payload", "## 5. Station acceptance", "## 6. If something does not work")]
                self.assertEqual(order, sorted(order))
        payload = self.blob(PAYLOAD_GUIDE)
        order = [payload.index(text) for text in ("--plan --phase-d", DESCRIPTOR_SHA256, "--apply --phase-d", "--activate",
                                                  "--require-current-station-policy", "Run Backup Now", "verify_backup_roundtrip.sh")]
        self.assertEqual(order, sorted(order))
        for path in (*GUIDES.values(), PAYLOAD_GUIDE):
            for block in re.findall(r"```bash\n(.*?)```", self.blob(path), re.S):
                subprocess.run(["bash", "-n"], input=block, text=True, check=True)


class R0191GuideCommandTests(TestCase):
    def test_the_read_only_program_of_the_guides_runs(self):
        for path in GUIDES.values():
            [program] = re.findall(r"manage\.py shell -v 0 -c '([^']*)'", git("show", f"{release_identity()}:{path}"))
            said = io.StringIO()
            with contextlib.redirect_stdout(said):
                exec(compile(program, path, "exec"), {})
            self.assertIn("analysis: [] | repairs, replacements and splits open: 0 | tracks: 0 ready: 0", said.getvalue())
