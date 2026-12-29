"""r0192: what a restore does with an inherited update job, with DB_PORT, and with GStreamer's namespaces.

Stage 30 runs for real here, against a throwaway PostgreSQL cluster of its own."""
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

from django.test import SimpleTestCase

from isadoraair import deploy_baseline
from isadoraair.tests.test_restore_tooling import RESTORE_DIR, Stage30RealPostgreSQLTestCase

JOB = "3f0c1f5e-6f0a-4d2b-9d53-0d7f2a1b7c11"
OLD = "9a1b2c3d-0000-4000-8000-000000000001"
PASSWORD = "r0192-not-a-real-secret"
# The columns stage 30 uses, with the constraints of updatecenter/migrations/0001_initial.py.
JOBS = f"""
CREATE TABLE updatecenter_updatejob (id uuid PRIMARY KEY, state varchar(32) NOT NULL, current_step varchar(64) NOT NULL,
  progress_detail varchar(500) NOT NULL, failure_classification varchar(64) NOT NULL, failure_detail text NOT NULL,
  finished_at timestamptz, plan_fingerprint varchar(64) NOT NULL, completed_log_snapshot text NOT NULL,
  active_lock smallint UNIQUE CHECK (active_lock IS NULL OR active_lock = 1));
INSERT INTO updatecenter_updatejob VALUES
  ('{OLD}', 'succeeded', 'staging_cleaned', 'done', '', '', '2026-12-01T00:00:00Z', 'aa', 'old log', NULL);
"""
RUNNING = f"""INSERT INTO updatecenter_updatejob VALUES
  ('{JOB}', 'running', 'services_restarted', 'Protected backend: services_restarted', '', '', NULL, 'bb', 'its log', 1);"""


class Stage30(Stage30RealPostgreSQLTestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="isadoraair-r0192-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        for sql in ("DROP DATABASE IF EXISTS isadoraair_restore_test", "DROP DATABASE IF EXISTS seed",
                    "DROP ROLE IF EXISTS station"):
            self._run_super("-c", sql)
        # A second name for this cluster's socket: "the default port", without going near a server on 5432.
        self.default_socket = self.sock_dir / ".s.PGSQL.5432"
        self.default_socket.unlink(missing_ok=True)
        self.default_socket.symlink_to(self.sock_dir / f".s.PGSQL.{self.port}")
        self.addCleanup(self.default_socket.unlink, missing_ok=True)

    def archive(self, jobs=""):
        self._run_super("-c", "CREATE DATABASE seed")
        self._run_super("-c", "CREATE TABLE django_migrations (id serial PRIMARY KEY, app text, name text); "
                              "INSERT INTO django_migrations (app, name) VALUES ('isadoraair', '0001_initial');" + jobs,
                        database="seed")
        root = self.tmp / "root"
        root.mkdir()
        subprocess.run([str(self.pg_bin / "pg_dump"), "-h", str(self.sock_dir), "-p", str(self.port), "-U", "postgres", "-Fc",
                        "-d", "seed", "-f", str(root / "database.dump")], check=True, capture_output=True)
        with tarfile.open(self.tmp / "backup.tar.gz", "w:gz") as tf:
            tf.add(root, arcname=".")
        return self.tmp / "backup.tar.gz"

    def stage30(self, archive, port_line, *extra, host=None, settings=None):
        target = self.tmp / "staging/opt/isadoraair"
        target.mkdir(parents=True, exist_ok=True)
        (target / ".env").write_text(settings if settings is not None else
                                     f"DB_USER=station\nDB_PASSWORD={PASSWORD}\nDB_HOST={host or self.sock_dir}\n{port_line}")
        env = {**os.environ, "PATH": f"{self.fakebin}:{self.pg_bin}:{os.environ['PATH']}", "PGHOST": str(self.sock_dir),
               "PGUSER": "postgres", "RESTORE_RECOVERY_RECEIPT_ROOT": str(self.tmp / "ledger")}
        env.pop("PGPORT", None)                          # the stage itself has to name the port
        done = subprocess.run([str(RESTORE_DIR / "30-postgresql.sh"), "--archive", str(archive), "--staging-root",
                               str(self.tmp / "staging"), "--apply", *extra], capture_output=True, text=True, env=env, timeout=60)
        output = done.stdout + done.stderr
        self.assertNotIn(PASSWORD, output)
        return done.returncode, output

    def rows(self, sql):
        return self._run_super("-tAc", sql, database="isadoraair_restore_test").stdout.strip()


class DatabasePortTests(Stage30):
    def test_no_port_line_means_the_default(self):
        code, output = self.stage30(self.archive(), "")
        self.assertEqual(code, 0, output)
        self.assertIn(":5432/", output)
        self.assertEqual(self.rows("SELECT count(*) FROM django_migrations"), "1")

    def test_an_empty_value_means_the_default_as_in_the_application(self):
        code, output = self.stage30(self.archive(), "DB_PORT=\n")
        self.assertEqual(code, 0, output)
        self.assertIn(":5432/", output)

    def test_the_standard_port_written_out(self):
        code, output = self.stage30(self.archive(), "DB_PORT=5432\n")
        self.assertEqual(code, 0, output)

    def test_another_port_is_used_by_every_command(self):
        self.default_socket.unlink()                     # nothing answers on 5432: any command without the port fails
        for line in (f"DB_PORT={self.port}\n", f"DB_PORT = '{self.port}'\n"):
            with self.subTest(line=line):
                code, output = self.stage30(self.archive() if "'" not in line else self.tmp / "backup.tar.gz", line,
                                            *(("--force-db",) if "'" in line else ()))
                self.assertIn(f":{self.port}/", output)
                if "'" not in line:
                    self.assertEqual(code, 0, output)

    def test_a_malformed_port_is_named_and_nothing_is_made(self):
        archive = self.archive()
        for value in ("abc", "0", "65536", "54 32", "5432;id", "-5432", "123456", "$(id)"):
            with self.subTest(value=value):
                code, output = self.stage30(archive, f"DB_PORT={value}\n")
                self.assertNotEqual(code, 0)
                self.assertIn("is not a port number from 1 to 65535", output)
                self.assertIn("FAILED while reading the database settings", output)
        self.assertEqual(self._run_super("-tAc", "SELECT count(*) FROM pg_roles WHERE rolname='station'").stdout.strip(), "0")

    def test_a_port_nobody_answers_on(self):
        code, output = self.stage30(self.archive(), "DB_PORT=1\n")
        self.assertNotEqual(code, 0)
        self.assertIn("PostgreSQL does not answer on port 1 ", output)
        self.assertIn("FAILED while connecting to PostgreSQL", output)
        self.assertEqual(self._run_super("-tAc", "SELECT count(*) FROM pg_roles WHERE rolname='station'").stdout.strip(), "0")

    def test_missing_credentials_are_named(self):
        archive = self.archive()
        for missing, settings in (("DB_USER", f"DB_PASSWORD={PASSWORD}\n"), ("DB_PASSWORD", "DB_USER=station\n")):
            with self.subTest(missing=missing):
                code, output = self.stage30(archive, "", settings=settings)
                self.assertNotEqual(code, 0)
                self.assertIn(f"{missing} is missing or empty", output)

    def test_a_damaged_dump_names_the_operation(self):
        archive = self.archive()
        (self.tmp / "root/database.dump").write_bytes(b"not a dump")
        with tarfile.open(archive, "w:gz") as tf:
            tf.add(self.tmp / "root", arcname=".")
        code, output = self.stage30(archive, "")
        self.assertNotEqual(code, 0)
        self.assertIn("FAILED while loading the dump with pg_restore", output)

    def test_a_load_that_was_cut_off_can_be_resumed(self):
        archive = self.archive("CREATE TABLE early (x text); INSERT INTO early SELECT md5(i::text) FROM generate_series(1, 20000) i;")
        whole = (self.tmp / "root/database.dump").read_bytes()
        for content, wanted in ((whole[:len(whole) // 2], False), (whole, True)):
            (self.tmp / "root/database.dump").write_bytes(content)
            with tarfile.open(archive, "w:gz") as tf:
                tf.add(self.tmp / "root", arcname=".")
            code, output = self.stage30(archive, "")
            self.assertEqual(code == 0, wanted, output)


class InheritedUpdateJobTests(Stage30):
    def test_a_job_listed_as_running_is_ended_and_nothing_else_changes(self):
        archive = self.archive(JOBS + RUNNING)
        code, output = self.stage30(archive, "")
        self.assertEqual(code, 0, output)
        self.assertIn(f"Update job {JOB}: ended as interrupted", output)
        self.assertEqual(self.rows("SELECT state, failure_classification, active_lock IS NULL, finished_at IS NOT NULL, current_step,"
                                   f" progress_detail, plan_fingerprint, completed_log_snapshot FROM updatecenter_updatejob WHERE id='{JOB}'"),
                         "interrupted|RESTORED_FROM_ARCHIVE|t|t|services_restarted|Protected backend: services_restarted|bb|its log")
        detail = self.rows(f"SELECT failure_detail FROM updatecenter_updatejob WHERE id='{JOB}'")
        self.assertIn('listed the update as "running" at step "services_restarted"', detail)
        self.assertEqual(self.rows(f"SELECT state, current_step, failure_detail, active_lock IS NULL FROM updatecenter_updatejob WHERE id='{OLD}'"),
                         "succeeded|staging_cleaned||t")
        # The lock is free: a new update can be admitted.
        self.rows("INSERT INTO updatecenter_updatejob VALUES (gen_random_uuid(), 'planned', '', '', '', '', NULL, '', '', 1)")
        self.assertEqual(self.rows("SELECT count(*) FROM updatecenter_updatejob WHERE active_lock=1"), "1")

    def test_a_later_update_is_not_touched_when_the_stage_is_resumed(self):
        archive = self.archive(JOBS + RUNNING)
        self.assertEqual(self.stage30(archive, "")[0], 0)
        self.rows(f"INSERT INTO updatecenter_updatejob VALUES ('{OLD[:-1]}2', 'running', '', '', '', '', NULL, '', '', 1)")
        before = self.rows("SELECT * FROM updatecenter_updatejob ORDER BY id")
        code, output = self.stage30(archive, "", "--resume")
        self.assertEqual(code, 0, output)
        self.assertIn("PASS (resumed/verified)", output)
        self.assertEqual(self.rows("SELECT * FROM updatecenter_updatejob ORDER BY id"), before)

    def test_an_adopted_database_is_settled_as_well(self):
        archive = self.archive(JOBS + RUNNING)
        self.assertEqual(self.stage30(archive, "")[0], 0)
        shutil.rmtree(self.tmp / "ledger")               # as if restored before there was a ledger, or by an earlier release
        self.rows(f"UPDATE updatecenter_updatejob SET state='running', active_lock=1, failure_detail='', finished_at=NULL WHERE id='{JOB}'")
        code, output = self.stage30(archive, "", "--resume", "--adopt-pre-ledger")
        self.assertEqual(code, 0, output)
        self.assertIn("PASS (adopted)", output)
        self.assertEqual(self.rows(f"SELECT state, active_lock IS NULL FROM updatecenter_updatejob WHERE id='{JOB}'"), "interrupted|t")

    def test_what_was_recorded_before_is_kept_in_the_reason(self):
        archive = self.archive(JOBS + RUNNING.replace("'', '', NULL", "'X', 'first reason', NULL"))
        self.assertEqual(self.stage30(archive, "")[0], 0)
        self.assertIn("Recorded before: first reason", self.rows(f"SELECT failure_detail FROM updatecenter_updatejob WHERE id='{JOB}'"))

    def test_an_archive_without_a_running_job(self):
        code, output = self.stage30(self.archive(JOBS), "")
        self.assertEqual(code, 0, output)
        self.assertIn("the archive lists none as running", output)

    def test_an_archive_from_before_the_update_center(self):
        code, output = self.stage30(self.archive(), "")
        self.assertEqual(code, 0, output)
        self.assertIn("no Update Center table", output)


class InheritedUpdateJobSourceTests(SimpleTestCase):
    def test_a_job_this_machines_updater_knows_is_left_alone(self):
        """The real store is root's, so the function runs here with stand-ins for psql and sudo."""
        text = (RESTORE_DIR / "30-postgresql.sh").read_text()
        body = text[text.index("settle_inherited_update_job() {"):]
        body = body[:body.index("\n}\n") + 3]
        for known, changed in (("0", False), ("1", True)):
            script = (f'log_info() {{ echo "$*"; }}; log_warn() {{ echo "$*"; }}; log_apply() {{ echo "$*"; }}\nsudo() {{ echo "sudo $*"; return {known}; }}\n'
                      f'psql() {{ case "$*" in *to_regclass*) echo t;; *"SELECT id"*) echo {JOB};; *) cat >/dev/null; echo UPDATED;; esac; }}\n'
                      f'DB_HOST=h DB_PORT=1 DB_USER=u RESTORE_DB_NAME=d RESTORE_STAGING_ROOT=\n{body}settle_inherited_update_job')
            out = subprocess.run(["bash", "-euo", "pipefail", "-c", script], capture_output=True, text=True)
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertIn(f"sudo test -e /var/lib/isadoraair-updater/jobs/{JOB}.json", out.stdout)
            self.assertEqual("UPDATED" in out.stdout, changed)
            self.assertEqual("left alone" in out.stdout, not changed)


class GStreamerNamespaceTests(SimpleTestCase):
    """In a new process each: a namespace someone else imported before would hide the fault."""

    def ask(self, before="", **env):
        code = ("import sys; sys.path.insert(0, sys.argv[1]);" + before +
                "from isadoraair.deploy_baseline import _check_gstreamer_gi_namespaces as c;"
                "[print(x.label.split()[-1], x.state, x.detail or '') for x in c()]")
        root = str(Path(deploy_baseline.__file__).resolve().parent.parent)
        done = subprocess.run([sys.executable, "-B", "-c", code, root], capture_output=True, text=True, env={**os.environ, **env})
        self.assertEqual(done.returncode, 0, done.stderr)
        return {line.split()[0]: line.split(maxsplit=2)[1:] for line in done.stdout.splitlines()}

    def test_a_sound_machine_passes(self):
        try:
            import gi
            gi.require_version("GstWebRTC", "1.0")
        except (ImportError, ValueError):
            self.skipTest("GStreamer's Python namespaces are not installed here")
        found = self.ask()
        self.assertEqual({name: state for name, (state, *_) in found.items()},
                         dict.fromkeys(deploy_baseline.REQUIRED_GST_GI_NAMESPACES, deploy_baseline.LEGACY_PASS))

    def test_a_missing_typelib_is_reported_by_name(self):
        found = self.ask("import gi; real = gi.require_version\n"
                         "def without(name, version):\n"
                         "    if name == 'GstWebRTC': raise ValueError('Namespace GstWebRTC not available')\n"
                         "    real(name, version)\n"
                         "gi.require_version = without\n")
        self.assertEqual(found["GstWebRTC"][0], deploy_baseline.LEGACY_MISSING)
        self.assertIn("not available", found["GstWebRTC"][1])
        self.assertEqual(found["GstSdp"][0], deploy_baseline.LEGACY_PASS)

    def test_a_typelib_that_is_there_but_cannot_be_loaded(self):
        """Its library is gone: require_version is content, only the import finds it."""
        with tempfile.TemporaryDirectory() as folder:
            source = next(Path("/usr/lib").glob("*/girepository-1.0/GstSdp-1.0.typelib"), None)
            if source is None:
                self.skipTest("no GstSdp typelib here")
            (Path(folder) / source.name).write_bytes(b"not a typelib")
            found = self.ask(GI_TYPELIB_PATH=folder)
        self.assertEqual(found["GstSdp"][0], deploy_baseline.LEGACY_MISSING)
        self.assertEqual(found["Gst"][0], deploy_baseline.LEGACY_PASS)

    def test_without_pygobject_everything_is_missing(self):
        found = self.ask("sys.modules['gi'] = None;")
        self.assertEqual({state for state, *_ in found.values()}, {deploy_baseline.LEGACY_MISSING})
        self.assertIn("PyGObject unavailable", found["Gst"][1])


class OlderReleaseBaselineTests(SimpleTestCase):
    """Stage 95 runs the restored release's own check; r0191's and older ones need the namespaces imported first."""

    OLD_CHECK = """
import sys
assert sys.argv[1:] == ["check_deploy_baseline", "--isa-user", "isa"], sys.argv
import gi
from gi import repository
missing = []
for name in ("Gst", "GstBase", "GstSdp", "GstWebRTC"):
    try:
        gi.require_version(name, "1.0")
        getattr(repository, name)
    except Exception:
        missing.append(name)
print("MISSING" if missing else "PASS", *missing)
sys.exit(bool(missing))
"""

    def run_check(self, *, preload=True, spoil=None):
        with tempfile.TemporaryDirectory() as raw:
            folder = Path(raw)
            (folder / "manage.py").write_text(self.OLD_CHECK)
            package = folder / "gi"
            (package / "repository").mkdir(parents=True)
            (package / "__init__.py").write_text("def require_version(name, version): pass\n")
            (package / "repository" / "__init__.py").write_text("")
            for name in ("Gst", "GstBase", "GstSdp", "GstWebRTC"):
                if name != spoil:
                    (package / "repository" / f"{name}.py").write_text("")
            text = (RESTORE_DIR / "95-validate.sh").read_text()
            code = text.split("GI_THEN_MANAGE='", 1)[1].split("\n'\n", 1)[0]
            command = ["-c", code] if preload else ["manage.py"]
            return subprocess.run([sys.executable, *command, "check_deploy_baseline", "--isa-user", "isa"], cwd=folder,
                                  capture_output=True, text=True, stdin=subprocess.DEVNULL)

    def test_the_old_check_alone_is_wrong(self):
        self.assertEqual(self.run_check(preload=False).stdout.split(), ["MISSING", "Gst", "GstBase", "GstSdp", "GstWebRTC"])

    def test_a_sound_machine_passes(self):
        result = self.run_check()
        self.assertEqual((result.returncode, result.stdout.split(), result.stderr), (0, ["PASS"], ""))

    def test_a_missing_namespace_still_fails_and_is_explained(self):
        result = self.run_check(spoil="GstWebRTC")
        self.assertEqual((result.returncode, result.stdout.split()), (1, ["MISSING", "GstWebRTC"]))
        self.assertIn("GStreamer namespace GstWebRTC cannot be loaded", result.stderr)


class PowerCutTests(SimpleTestCase):
    """What the ledger calls complete has to be on the disk."""

    def test_the_stage_is_flushed_before_the_ledger_says_it_is_complete(self):
        tmp = Path(tempfile.mkdtemp(prefix="isadoraair-r0192-"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        archive = tmp / "backup.tar.gz"
        with tarfile.open(archive, "w:gz") as tf:
            (tmp / "MANIFEST.txt").write_text(f"IsadoraAir Git SHA: {'a' * 40}\n")
            tf.add(tmp / "MANIFEST.txt", arcname="./MANIFEST.txt")
        ledger, seen = tmp / "ledger", tmp / "seen"
        for staging, flushed in (("", True), (str(tmp / "staging"), False)):
            shutil.rmtree(ledger, ignore_errors=True)
            seen.unlink(missing_ok=True)
            done = subprocess.run(["bash", "-euc", f"""
                source {RESTORE_DIR}/lib.sh
                sync() {{ if [ -e "$(restore_ledger_path)" ]; then echo late; else echo first; fi >> {seen}; }}
                RESTORE_ARCHIVE={archive} RESTORE_TARGET_ROOT={tmp}/target RESTORE_STAGING_ROOT={staging}
                restore_ledger_record 40-station-content; test -s "$(restore_ledger_path)" """],
                capture_output=True, text=True, timeout=60, env={**os.environ, "RESTORE_RECOVERY_RECEIPT_ROOT": str(ledger)})
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            self.assertEqual(seen.read_text() if seen.exists() else "", "first\n" if flushed else "")

    def test_a_checkout_gets_its_name_only_when_it_is_complete_and_flushed(self):
        script = (RESTORE_DIR.parent / "recover_from_backup.sh").read_text(encoding="utf-8")
        for steps in (('cp -a "$APP_SEED/." /opt/isadoraair.restoring/', "  sync\n", "sudo mv /opt/isadoraair.restoring /opt/isadoraair\n"),
                      ('git clone "$bundle" "$target.restoring"', "  sync\n", 'mv "$target.restoring" "$target"\n')):
            at = -1
            for step in steps:
                at = script.index(step, at + 1)


class SpeechStageResumeTests(SimpleTestCase):
    """Stage 70 is complete without a receipt when the archive holds no speech engine."""

    def resume(self, components):
        tmp = Path(tempfile.mkdtemp(prefix="isadoraair-r0192-tts-"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        stages = tmp / "deploy" / "restore"
        shutil.copytree(RESTORE_DIR, stages)
        with (stages / "lib.sh").open("a", encoding="utf-8") as lib:
            lib.write(
                "\nrestore_ledger_stage_state() { echo complete; }\n"
                "restore_ledger_record() { echo \"recorded $1\"; }\n"
                f"restore_archive_recovery_metadata() {{ echo '{{\"included_components\": {components}}}'; }}\n"
                "restore_verify_component_receipt() { return 1; }\n"
                "restore_locate_recovery_payload() { mkdir -p \"$1\"; RESTORE_RECOVERY_PAYLOAD_FOUND=1; }\n"
                "restore_manage() { echo '{}'; }\n"
            )
        target = tmp / "staging" / "opt" / "isadoraair"
        target.mkdir(parents=True)
        (target / "manage.py").touch()
        archive = tmp / "archive.tar.gz"
        archive.touch()
        return subprocess.run(
            ["bash", str(stages / "70-tts.sh"), "--archive", str(archive), "--staging-root",
             str(tmp / "staging"), "--resume", "--apply"],
            capture_output=True, text=True, timeout=60,
        )

    def test_an_archive_without_speech_engines_can_be_resumed(self):
        result = self.resume('["protected_updater"]')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("recorded 70-tts", result.stdout)

    def test_a_missing_receipt_for_a_declared_engine_is_still_refused(self):
        result = self.resume('["kokoro"]')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("resume verification FAILED", result.stdout + result.stderr)
