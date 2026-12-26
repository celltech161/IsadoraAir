"""Immutable r0188 release contract: Hidden Track Detection with jiter, installed by hand, from r0187."""

import contextlib
import fcntl
import functools
import hashlib
import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from django.conf import settings
from django.db import connection
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings

from . import test_r0187_release as previous
from .phase_b_helpers import config_dict
from .test_r0167_release import active_policy
from isadoraair_updater import release as trusted_release
from isadoraair_updater.config import validate_config_dict
from isadoraair_updater.executor import ExecutionError, Executor
from isadoraair_updater.jobs import JobStore
from isadoraair_updater.process import CommandRunner

from library.models import Artist, Category, CategoryKind, Track
from library.services.engine_restart_safety import plan_restarts_engine
from monitoring.services.release_status import installed_release_id
from updatecenter import cross_check, manifest as application_manifest, planner
from updatecenter.models import UpdateJob
from updatecenter.views import _execution_blockers


ROOT, git, repository, base = previous.ROOT, previous.git, previous.repository, previous.base
# The r0187 release commit (published main).
R0187 = "cdb637ee72e18db41d4f35fde56170a9d6012d2e"
R0187_TREE = "f4f254a9a56b169225ba85082c1d241d90ede0ca"
# The engineering commits, newest first. The first, the direct parent, is the accepted candidate.
REVIEWED = ("45992d3d2c2cd0fe6511eeb69a141481a69c93c5",
            "57cc214ff080cf93f9b126717908a921a52cee43",
            "3c1eeeb26ba37707faf3e436fd03e1fb7c2a92a9",
            "e9be3ad1305b10c983e388c9d99dcb3be14b49d3",
            "d0cafe1bea822cc89cd40d4167855368924b8a55",
            "304064b375b56ee0d635e452ca462f1583f09a85",
            "a635b4e856fd12374434862e9363b6a284706148",
            "a88ba4487d17ddd989d732478fbe9d530e9cd3fa")
ACCEPTED_TREE = "565af65aba769a605d3e461209ba450fc73a561c"
MANIFEST = "deploy/releases/r0188.json"
NOTES = "docs/releases/r0188.md"
DEPENDENCY = "docs/releases/r0188_dependencies.json"
SCRIPT = "docs/releases/r0188_manual_install.sh"
STATE = "docs/releases/r0188_station_state.py"
JITER_PAGE = "docs/hidden_track_detection/JITER_INSTALLATION.md"
GUIDES = {station: f"docs/releases/r0188_installation_{station.lower()}.md" for station in ("KOGR", "WRJE")}
#: The release commit adds these, rewrites the page about the package and drops the first draft of the program.
RELEASE_CHANGES = {*(f"A {path}" for path in (MANIFEST, NOTES, DEPENDENCY, SCRIPT, STATE, *GUIDES.values(),
                                              "updatecenter/tests/test_r0188_release.py")),
                   f"M {JITER_PAGE}", "D docs/hidden_track_detection/install_jiter.sh"}
#: Every file outside documentation and tests that differs from r0187.
PRODUCT = {
    "M library/services/hidden_track_detection.py",
    "M library/services/waveform_cache.py",
    "M library/templates/library/reports.html",
    "M library/views.py",
    "M requirements.txt",
}
RESTARTS = ("isadoraair-gunicorn",)
REQUIREMENTS_SHA = "d13d50e211ff7ac86d317696fac0eccaeade094b6bf33c7b7dcf288dbee58c78"
WHEEL_SHA = "60c07388a4a4222a42d8b3dc9f003ef051436f546a7674ab85163c9e771cea9e"
BLOCKED = ["Python requirements changes require manual handling."]
SUPERUSER = SimpleNamespace(user=SimpleNamespace(is_superuser=True))


def release_identity():
    commits = git("log", "--full-history", "--no-renames", "--diff-filter=A", "--format=%H",
                  "HEAD", "--", MANIFEST).splitlines()
    assert len(commits) == 1, f"{MANIFEST} introduction commits: {commits!r}"
    return commits[0]


def known_units():
    return trusted_release.resolve_known_managed_units(active_policy=active_policy())


@functools.lru_cache
def fingerprint():
    return trusted_release.derive_plan(repository(), release_identity(), R0187, "r0188", known_units=known_units()).fingerprint


def digest_at(commit, path):
    return hashlib.sha256(subprocess.check_output(["git", "-C", str(ROOT), "show", f"{commit}:{path}"])).hexdigest()


class R0188ReleaseContractTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.release = release_identity()
        cls.raw = git("show", f"{cls.release}:{MANIFEST}") + "\n"
        cls.manifest = json.loads(cls.raw)
        cls.repo = repository()
        cls.units = known_units()
        cls.chain = trusted_release.load_chain(cls.repo, cls.release)

    def blob(self, path):
        return git("show", f"{self.release}:{path}")

    def test_history_is_linear_from_r0187_through_the_accepted_commits(self):
        self.assertEqual(git("rev-parse", f"{R0187}^{{tree}}"), R0187_TREE)
        self.assertEqual(git("rev-parse", f"{REVIEWED[0]}^{{tree}}"), ACCEPTED_TREE)
        line = [self.release, *(git("rev-parse", commit) for commit in REVIEWED), R0187]
        self.assertEqual(git("rev-list", "--parents", f"{R0187}..{self.release}").splitlines(),
                         [f"{commit} {parent}" for commit, parent in zip(line, line[1:])])      # no merges: GitHub rule on main

    def test_the_release_is_the_accepted_product_and_its_documents(self):
        def changes(old, new, *paths):
            return {line.replace("\t", " ") for line in
                    git("diff", "--name-status", "--no-renames", old, new, "--", *paths).splitlines()}
        self.assertEqual(changes(REVIEWED[0], self.release), RELEASE_CHANGES)
        self.assertEqual(changes(R0187, self.release, ".", ":!docs", ":!*.md", ":(exclude,glob)**/tests/**",
                                 f":!{MANIFEST}"), PRODUCT)

    def test_chain_identifies_r0188_only_at_introduction(self):
        self.assertEqual([entry.manifest.release_id for entry in self.chain],
                         [f"r{number:04d}" for number in range(1, 189)])
        self.assertEqual([(entry.manifest.release_id, entry.commit) for entry in self.chain[-2:]],
                         [("r0187", R0187), ("r0188", self.release)])
        self.assertEqual((installed_release_id(self.release), installed_release_id(R0187)), ("r0188", "r0187"))
        for commit in REVIEWED:
            self.assertIsNone(installed_release_id(git("rev-parse", commit)), commit)
        paths = ("deploy/releases", "deploy/migration_authorizations")
        before = git("ls-tree", "-r", R0187, "--", *paths).splitlines()
        after = git("ls-tree", "-r", self.release, "--", *paths).splitlines()
        self.assertEqual([line for line in after if line.partition("\t")[2] != MANIFEST], before)

    def test_manifest_declares_the_requirement_and_one_restart(self):
        manifest = application_manifest.validate_manifest_dict(self.manifest, source_label=MANIFEST)
        self.assertEqual((manifest.release_id, manifest.previous_release_id, manifest.minimum_updater_protocol_version),
                         ("r0188", "r0187", 5))
        self.assertEqual(self.manifest["minimum_supported_release_id"], "r0187")
        self.assertEqual((tuple(manifest.migrations_required), manifest.migration_compatibility), ((), None))
        self.assertEqual(tuple(manifest.services_requiring_restart), RESTARTS)
        self.assertIs(manifest.python_requirements_changed, True)
        self.assertEqual((manifest.requirements_sha256, digest_at(self.release, "requirements.txt")), (REQUIREMENTS_SHA,) * 2)
        for field in base.EMPTY_FIELDS:
            self.assertEqual(self.manifest[field], [], field)
        for field in set(base.FALSE_FIELDS) - {"python_requirements_changed"}:
            self.assertIs(self.manifest[field], False, field)       # includes collectstatic_required
        self.assertIsNone(manifest.protected_runtime)
        self.assertLessEqual(len(self.manifest["summary"]), 500)
        self.assertEqual(self.raw, json.dumps(self.manifest, indent=2) + "\n")
        self.assertEqual(list(cross_check.cross_check_release(
            manifest, self.release, ROOT, planner.app_label_paths_for_checkout(ROOT), R0187,
        )), [])

    def test_trusted_plan_restarts_gunicorn_and_is_left_to_the_operator(self):
        plan = trusted_release.derive_plan(self.repo, self.release, R0187, "r0188", known_units=self.units)
        self.assertEqual((plan.installed_release_id, plan.installed_commit, plan.target_commit, plan.releases_in_plan),
                         ("r0187", R0187, self.release, ("r0188",)))
        self.assertEqual((plan.services_requiring_restart, plan.migrations_required, plan.migration_compatibility),
                         (RESTARTS, (), None))
        self.assertFalse(plan_restarts_engine(plan))
        self.assertEqual(trusted_release.manual_blockers(plan, known_units=self.units), ("PYTHON_REQUIREMENTS_MANUAL",))
        for field in (*base.EMPTY_FIELDS, *base.FALSE_FIELDS, "protected_runtime", "protected_runtime_transition"):
            if field != "python_requirements_changed":
                self.assertFalse(getattr(plan, field), field)

    def test_one_requirement_and_no_unit_static_migration_or_runtime_change(self):
        self.assertEqual([line for line in git("diff", "-U0", R0187, self.release, "--", "requirements.txt").splitlines()
                          if re.match(r"[-+][^-+]", line)], ["+jiter==0.21.0"])
        self.assertEqual(git("diff", "--name-only", R0187, self.release, "--", "deploy", f":!{MANIFEST}", "static",
                             ":(glob)**/static/**", ":(glob)**/migrations/**", ":(glob)*/**/requirements*.txt"), "")
        descriptor = json.loads(self.blob("deploy/updater_runtime/protected-runtime-descriptor.json"))
        self.assertEqual((descriptor["generation"], descriptor["manifest_protocol_version"]), (16, 5))

    def test_the_dependency_record_is_what_the_program_installs(self):
        record = json.loads(self.blob(DEPENDENCY))
        self.assertEqual((record["baseline_commit"], record["accepted_engineering_commit"], record["accepted_engineering_tree"],
                          record["requirements_sha256"]), (R0187, REVIEWED[0], ACCEPTED_TREE, REQUIREMENTS_SHA))
        wheel, script = record["distribution"], self.blob(SCRIPT)
        self.assertEqual((wheel["version"], wheel["sha256"], wheel["dependencies"]), ("0.21.0", WHEEL_SHA, []))
        for line in (f"BASELINE={R0187}", f"REQUIREMENTS_SHA={REQUIREMENTS_SHA}", f"VERSION={wheel['version']}",
                     f"WHEEL={wheel['filename']}", f"WHEEL_SHA={WHEEL_SHA}", f"MANIFEST={MANIFEST}",
                     f"WHEEL_URL={wheel['url'].removesuffix(wheel['filename'])}$WHEEL"):
            self.assertIn(f"\n{line}", script)
        self.assertTrue(wheel["url"].startswith("https://files.pythonhosted.org/"))
        self.assertNotRegex(script, r"uninstall -|force-reinstall|reset --hard|stop isadoraair|approval|--force")
        self.assertEqual(re.findall(r"sudo systemctl \w+ \S+", script.split("sudo -v")[1].split("confirm()")[0])[0],
                         "sudo systemctl restart isadoraair-gunicorn")

    def test_release_documents_carry_the_contract(self):
        notes = " ".join(self.blob(NOTES).replace("**", "").split())
        for text in (R0187, "jiter==0.21.0", "PYTHON_REQUIREMENTS_MANUAL", "The audio engine is not restarted", "No migration",
                     "Nothing is reanalyzed automatically", "The hard disk of WRJE was not measured"):
            self.assertIn(text, notes, text)
        for station, path in GUIDES.items():
            with self.subTest(station=station):
                raw = self.blob(path)
                guide = " ".join(raw.replace("**", "").split())
                for text in (f"This guide is for {station} only", "needs its own authorization", "Without all four, stop", "Python 3.14, x86_64",
                             "whatever happens, finish with part 4", "Only `isadoraair-gunicorn` may appear there",
                             "the Update Center recognizes r0188", "Do not uninstall that one", "`0 changed`", "do not uninstall Jiter",
                             "Do not check out r0187 by hand", "Start no analysis of the whole Library", "following numbered release"):
                    self.assertIn(text, guide, text)
                order = [raw.index(text) for text in (
                    "stop isadoraair-analyze.path isadoraair-analyze.timer", "is-active isadoraair-analyze.service", "fetch --no-tags origin",
                    "show COMMIT:", "install.sh begin", "install.sh package", "install.sh advance", "install.sh confirm", "## 3. Qualification",
                    "r0188_station_state.py", "start isadoraair-analyze.path isadoraair-analyze.timer", "## 5. Recovery")]
                self.assertEqual(order, sorted(order))
                for block in re.findall(r"```bash\n(.*?)```", raw, re.S):
                    subprocess.run(["bash", "-n"], input=block, text=True, check=True)
        wrje = " ".join(self.blob(GUIDES["WRJE"]).replace("**", "").split())
        for text in ("First, the hard disk", "station_benchmark.py", "No duration is required of WRJE", "CHECKPOINT="):
            self.assertIn(text, wrje, text)
        subprocess.run(["bash", "-n"], input=self.blob(SCRIPT), text=True, check=True)


class R0188StationStateTests(TestCase):
    def test_the_record_names_what_changed_and_nothing_else(self):
        kind, _ = CategoryKind.objects.get_or_create(code="music", defaults={"name": "Music"})
        track = Track.objects.create(title="Cut", artist=Artist.objects.create(name="Example"), filepath="/nonexistent/cut.flac",
                                     category=Category.objects.create(code="Example", name="Example", kind=kind), ready2air=True)
        program = git("show", f"{release_identity()}:{STATE}")

        def record():
            said = io.StringIO()
            with contextlib.redirect_stdout(said):
                exec(compile(program, STATE, "exec"), {})
            return said.getvalue()
        with tempfile.TemporaryDirectory() as folder:
            waveforms = Path(folder) / "waveforms"
            waveforms.mkdir()
            (waveforms / "1.json").write_text("{}")
            with override_settings(WAVEFORMS_DIR=str(waveforms)), mock.patch.dict(os.environ, RECORD=folder):
                self.assertIn("record 1: 1 Tracks, 1 cue points, 0 analysis jobs", record())
                Track.objects.filter(pk=track.pk).update(play_count=5, last_played_at=datetime.now(timezone.utc))
                self.assertEqual(record().count(": 0 changed since record 1"), 5)
                with connection.cursor() as cursor:
                    cursor.execute("UPDATE library_track SET cue_in_seconds = 1.5")
                (waveforms / "1.json").write_text("{ }")
                said = record()
        self.assertIn(f"cue points: 1 changed since record 2 {track.pk}", said)
        self.assertIn("waveform files: 1 changed since record 2 1.json", said)
        self.assertEqual(said.count(": 0 changed"), 3)


SYSTEMCTL = r"""#!/bin/bash
# Stands in for systemd: the units of a station, of which only Gunicorn is a real process.
s=$FAKE_STATE; [ "$1" = systemctl ] && shift
case $1 in
  is-active) cat "$s/active-$2" 2>/dev/null || { echo inactive; exit 3; };;
  show) shift; for u in "$@"; do [ "$u" = -p ] && break; n=$(cat "$s/restarts-$u" 2>/dev/null | wc -l); echo "Id=$u.service"; echo "MainPID=$((1000 + n))"; echo "InvocationID=$u-$n"; done;;
  restart)
    echo x >> "$s/restarts-$2"; [ -e "$s/refuse-restart" ] && exit 1
    [ "$2" = isadoraair-gunicorn ] || exit 0
    if [ -s "$s/pid" ]; then kill "$(cat "$s/pid")"; while kill -0 "$(cat "$s/pid")" 2>/dev/null; do sleep 0.05; done; fi
    cd "$APP" && exec 9>&- >> "$s/gunicorn.log" 2>&1 < /dev/null
    setsid "$APP/venv/bin/python" -B -m gunicorn isadoraair.wsgi:application --bind 127.0.0.1:8000 --workers 1 --pid "$s/pid" &
    ;;
esac
"""


class R0188ManualInstallationTests(TransactionTestCase):
    """The operator's program on a station made for this test: a checkout at r0187 with its own venv, database and Gunicorn."""

    def setUp(self):
        self.release = release_identity()
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.app, self.state, home, tools = (self.tmp / name for name in ("station", "state", "home", "tools"))
        for folder in (self.state, home, tools):
            folder.mkdir()
        self.run_git("clone", "--shared", "--no-checkout", "--quiet", str(ROOT), str(self.app), cwd=self.tmp)
        self.run_git("switch", "--quiet", "-C", "main", R0187)
        self.run_git("config", "remote.origin.url", "https://github.com/celltech161/IsadoraAir.git")
        self.run_git("update-ref", "refs/remotes/origin/main", self.release)
        subprocess.run([sys.executable, "-m", "venv", "--system-site-packages", str(self.app / "venv")], check=True, capture_output=True)
        site = next((self.app / "venv/lib").glob("python3*/site-packages"))
        (site / "test-environment.pth").write_text("\n".join(p for p in sys.path if p.startswith(sys.prefix) and p.endswith("-packages")) + "\n")
        self.site = site
        (tools / "systemctl").write_text(SYSTEMCTL)
        (tools / "sudo").write_text('#!/bin/bash\necho "$*" >> "$FAKE_STATE/sudo"; [ "$1" = -v ] || exec "$@"\n')
        for tool in tools.iterdir():
            tool.chmod(0o755)
        self.receipt = home / ".local/state/isadoraair/backup-assurance/last-success.json"
        self.receipt.parent.mkdir(parents=True)
        self.backup()
        database = connection.settings_dict
        self.env = {**os.environ, "APP": str(self.app), "HOME": str(home), "FAKE_STATE": str(self.state), "PATH": f"{tools}:{os.environ['PATH']}",
                    **{f"DB_{key}": str(database[key]) for key in ("NAME", "USER", "PASSWORD", "HOST", "PORT")},
                    "ALLOWED_HOSTS": "localhost,127.0.0.1", "WHEEL_FILE": str(self.wheel())}
        self.env.pop("CHECKPOINT", None)
        self.identity = [self.release, git("rev-parse", f"{self.release}^{{tree}}"), digest_at(self.release, MANIFEST), fingerprint()]
        self.addCleanup(self.stop_gunicorn)

    def wheel(self):
        """The reviewed wheel, if this test environment carries it. Tests have no network."""
        return Path(sys.prefix) / "share/wheels/jiter-0.21.0-cp314-cp314-manylinux2014_x86_64.manylinux_2_17_x86_64.whl"

    def stop_gunicorn(self):
        with contextlib.suppress(OSError, ValueError):
            os.kill(int((self.state / "pid").read_text()), signal.SIGTERM)
        # Its database connections must be gone before the tables are emptied.
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = current_database() AND pid <> pg_backend_pid()")

    def backup(self, commit=R0187, hours=2):
        done = datetime.now(timezone.utc) - timedelta(hours=hours)
        self.receipt.write_text(json.dumps({"git_sha": commit, "git_dirty": False, "remote_filename": "backup.tar.gz",
                                            "completed_at": done.strftime("%Y-%m-%dT%H:%M:%SZ")}))

    def run_git(self, *args, cwd=None):
        return subprocess.run(["git", *args], cwd=cwd or self.app, check=True, capture_output=True, text=True).stdout.strip()

    def program(self, step, record="record", *identity, **env):
        script = self.tmp / "install.sh"
        script.write_text(git("show", f"{self.release}:{SCRIPT}") + "\n")
        done = subprocess.run(["bash", str(script), step, str(self.tmp / record), *identity], env={**self.env, **env},
                              capture_output=True, text=True, timeout=120)
        return done.returncode, done.stdout + done.stderr

    def refuses(self, text, step="begin", record=None, identity=None, **env):
        record = record or f"record-{uuid.uuid4().hex[:6]}"
        code, said = self.program(step, record, *(identity or self.identity if step == "begin" else ()), **env)
        self.assertNotEqual(code, 0, said)
        self.assertIn("STOPPED: ", said)
        self.assertIn(text, said)
        self.assertEqual(self.run_git("rev-parse", "HEAD"), R0187)
        self.assertFalse((self.state / "sudo").exists(), "nothing needs sudo before everything is checked")

    def accepts(self, step, text, record="record", **env):
        code, said = self.program(step, record, *(self.identity if step == "begin" else ()), **env)
        self.assertEqual(code, 0, said)
        self.assertIn(text, said)
        return said

    def test_it_stops_at_everything_that_is_not_as_authorized(self):
        commit, tree, manifest, plan = self.identity
        self.refuses("not on the published main", identity=[REVIEWED[0][:-1] + "0", tree, manifest, plan])
        self.refuses("the tree is not", identity=[commit, "0" * 40, manifest, plan])
        self.refuses("the manifest is not", identity=[commit, tree, "0" * 64, plan])
        self.refuses("not the authorized one", identity=[commit, tree, manifest, "0" * 64])
        self.refuses("must be complete", identity=[commit[:8], tree, manifest, plan])
        (self.app / "left-over.py").write_text("")
        self.refuses("not clean")
        (self.app / "left-over.py").unlink()
        self.run_git("switch", "--quiet", "-c", "other")
        self.refuses("branch main")
        self.run_git("switch", "--quiet", "main")
        self.backup(commit="0" * 40)
        self.refuses("no backup of r0187")
        self.backup(hours=31)
        self.refuses("no backup of r0187")
        self.backup()
        for unit in ("isadoraair-analyze.service", "isadoraair-analyze.timer"):
            (self.state / f"active-{unit}").write_text("activating\n")
            self.refuses(f"{unit} is still active")
            (self.state / f"active-{unit}").unlink()
        job = UpdateJob.objects.create(installed_release_id="r0186", target_release_id="r0187", installed_commit="1" * 40,
                                       target_commit="2" * 40, active_lock=1, initiated_by_username="operator")
        self.refuses("an Update Center job is active")
        job.delete()
        handle = os.open(self.app / "venv", os.O_RDONLY)
        try:
            fcntl.flock(handle, fcntl.LOCK_EX)
            self.refuses("another run of this procedure is active")
        finally:
            os.close(handle)

    def test_an_unexpected_jiter_is_left_alone(self):
        if not self.wheel().is_file():
            self.skipTest("this test environment carries no jiter wheel")
        self.accepts("begin", "everything is as authorized", CHECKPOINT="snapshot of today")
        self.assertEqual((self.tmp / "record/checkpoint").read_text(), "snapshot of today\n")
        info = self.site / "jiter-0.20.1.dist-info"
        info.mkdir()
        (info / "METADATA").write_text("Metadata-Version: 2.1\nName: jiter\nVersion: 0.20.1\n")
        self.refuses("an unexpected jiter is installed (other: 0.20.1", step="package", record="record")
        self.refuses("the package step is not complete", step="advance", record="record")
        self.assertTrue(info.is_dir())
        shutil.rmtree(info)
        bad = self.tmp / "other.whl"
        bad.write_bytes(self.wheel().read_bytes() + b"x")
        (self.tmp / f"record/{self.wheel().name}").unlink()
        self.refuses("not the reviewed one", step="package", record="record", WHEEL_FILE=str(bad))
        self.assertEqual(list(self.site.glob("jiter*")), [])

    def test_the_installation_and_the_update_after_it(self):
        if not self.wheel().is_file():
            self.skipTest("this test environment carries no jiter wheel")
        subprocess.run([str(self.app / "venv/bin/python"), "-B", "manage.py", "collectstatic", "--noinput"], cwd=self.app, env=self.env,
                       check=True, capture_output=True)
        subprocess.run(["bash", str(self.tmp / "tools/systemctl"), "restart", "isadoraair-gunicorn"], env=self.env, check=True)
        self.addCleanup(lambda: print((self.state / "gunicorn.log").read_text()[-1500:]) if self._outcome.result.failures else None)
        self.assertEqual(self.job(R0187, "r0188", self.release, self.identity[3])[0], ("manual_intervention_required", "MANUAL_PREREQUISITE"))

        self.accepts("begin", "everything is as authorized")
        self.assertIn("no other package changed", self.accepts("package", "jiter 0.21.0 is installed"))
        self.assertEqual(self.run_git("rev-parse", "HEAD"), R0187)
        # The gate does not depend on the package.
        with mock.patch.object(settings, "BASE_DIR", self.app):
            plan = planner.build_plan(self.app)
        self.assertEqual(_execution_blockers(SUPERUSER, plan, {"ready": True}, None), BLOCKED)
        self.assertEqual(plan.fingerprint, self.identity[3])
        # Once more with a new record: the same files are recognized and left alone.
        self.accepts("begin", "everything is as authorized", record="second")
        self.accepts("package", "already installed, with the files of this wheel", record="second")

        engine = subprocess.check_output([str(self.tmp / "tools/systemctl"), "show", "isadoraair-engine"], env=self.env)
        # The page comes from r0187's Gunicorn with its real fence.
        said = self.accepts("advance", "r0188 is in service; the audio engine was not restarted")
        print("rehearsal:", (self.tmp / "record/window.txt").read_text().strip())
        self.assertEqual(self.run_git("rev-parse", "HEAD"), self.release)
        self.assertEqual((self.state / "sudo").read_text(), "-v\nsystemctl restart isadoraair-gunicorn\n")
        self.assertEqual(subprocess.check_output([str(self.tmp / "tools/systemctl"), "show", "isadoraair-engine"], env=self.env), engine)
        self.assertEqual(set(re.findall(r"InvocationID=(\S+)-\d", said)), {"isadoraair-gunicorn"})
        self.assertIn("installed: r0188", self.accepts("confirm", "the Update Center recognizes r0188"))

        # An ordinary release after it: no blocker, and the protected executor passes the gate.
        self.run_git("switch", "--quiet", "--detach")
        manifest = json.loads(git("show", f"{R0187}:{previous.MANIFEST}"))
        manifest.update(release_id="r0189", previous_release_id="r0188", minimum_supported_release_id="r0188", migrations_required=[],
                        migration_compatibility=None, services_requiring_restart=["isadoraair-gunicorn"], summary="Rehearsal only.")
        (self.app / "deploy/releases/r0189.json").write_text(json.dumps(manifest, indent=2) + "\n")
        self.run_git("add", "deploy/releases/r0189.json")
        self.run_git("-c", "user.name=Rehearsal", "-c", "user.email=rehearsal@example.invalid", "commit", "--quiet", "-m", "r0189, rehearsal")
        later = self.run_git("rev-parse", "HEAD")
        self.run_git("switch", "--quiet", "main")
        self.run_git("update-ref", "refs/remotes/origin/main", later)
        plan = planner.build_plan(self.app)
        self.assertEqual((plan.safety_status, plan.installed_release_id, plan.target_release_id, plan.target_commit),
                         (planner.SafetyStatus.READY_TO_PLAN, "r0188", "r0189", later), plan.safety_detail)
        self.assertEqual(_execution_blockers(SUPERUSER, plan, {"ready": True}, None), [])
        self.assertEqual(self.job(self.release, "r0189", later, plan.fingerprint), (("failed", "REHEARSAL_ENDS_HERE"), True))

    def job(self, installed, target, tip, fingerprint):
        """The protected executor with the station's history, up to the step after its gates. Returns its verdict and whether it got there."""
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        config = validate_config_dict(config_dict(root, str(root / "upstream.git")), allow_local_repository=True)
        store = JobStore(config.jobs_root, config.logs_root, acquire_daemon_lock=False)
        self.addCleanup(store.close)
        executor = Executor(config, store, CommandRunner())
        executor.active_policy = active_policy()
        real = trusted_release.TrustedRepository(self.app / ".git", upstream="", branch="main", runner=CommandRunner())
        job_id = str(uuid.uuid4())
        store.accept(job_id, target, fingerprint)
        with (mock.patch.object(executor, "repository", real), mock.patch.object(real, "fetch", return_value=tip),
              mock.patch.object(executor, "_live_identity", return_value={"branch": "main", "head": installed}),
              mock.patch.object(executor, "_validate_current_schema", side_effect=ExecutionError("REHEARSAL_ENDS_HERE", "")) as schema,
              mock.patch.object(executor, "_advance_source") as advance):
            state = executor.execute(job_id)
        advance.assert_not_called()
        return (state["state"], state["failure_classification"]), "trusted_plan_validated" in state["milestones"] and schema.called
