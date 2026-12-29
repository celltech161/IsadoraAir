"""What a backup carries beyond Git and the database, and what a restore does with it. Invented names only."""
import json, os, shutil, subprocess, sys, tarfile, tempfile
from pathlib import Path
from django.test import SimpleTestCase

REPO = Path(__file__).resolve().parents[2]
STATE = REPO / "deploy/restore/station_state.py"


def git(cwd, *args):
    return subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@example.invalid", *args], cwd=cwd,
                          check=True, capture_output=True, text=True).stdout.strip()


class Base(SimpleTestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()); self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = self.tmp / "home"; self.units = self.tmp / "units"; self.out = self.tmp / "state"
        self.home.mkdir(); self.units.mkdir()

    def repo(self, path, **files):
        path.mkdir(parents=True); git(path, "init", "-q", "-b", "main")
        (path / "code.py").write_text("x = 1\n"); (path / ".gitignore").write_text(".env\n*.log\nsounds/\n")
        git(path, "add", "code.py", ".gitignore"); git(path, "commit", "-qm", "c")
        return path

    def state(self, *args, home=None):
        return subprocess.run([sys.executable, "-I", str(STATE), *args, "--home", str(home or self.home), "--unit-dir", str(self.units)],
                              capture_output=True, text=True)

    def write(self, path, text="x"):
        path.parent.mkdir(parents=True, exist_ok=True); path.write_text(text); return path


class StationStateTests(Base):
    def collect(self):
        r = self.repo(self.home / "syndicated-ingest")
        for name in ("show/state.json", "show/downloaded.json", "show/get.log", "show/old.bak", "venv/x.json",
                     "social/session.txt", "birds/The-Secret-Life.mp3"):
            self.write(r / name, name)
        self.write(self.units / "odd-name-poll.timer", "[Timer]\n"); self.write(self.units / "a.timer.d/20-mine.conf")
        self.write(self.units / "a.timer.d/05-update-hold.conf"); (self.units / "linked.service").symlink_to("/dev/null")
        done = self.state("collect", "--output", str(self.out)); self.assertEqual(done.returncode, 0, done.stderr)
        return {str(p.relative_to(self.out)) for p in self.out.rglob("*") if p.is_file()}

    def test_collects_units_of_any_name_and_histories(self):
        got = self.collect()
        self.assertLessEqual({"units/odd-name-poll.timer", "units/a.timer.d/20-mine.conf", "companions/syndicated-ingest/show/state.json",
                              "companions/syndicated-ingest/show/downloaded.json"}, got)
        self.assertFalse([n for n in got if any(w in n for w in ("hold", "linked", ".log", ".bak", "venv", "session", ".mp3"))])

    def test_login_files_are_named_for_encryption_only(self):
        self.collect()
        self.assertEqual(self.state("logins").stdout, "syndicated-ingest/social/session.txt\0")
        self.assertIn("social/session.txt: login file", (self.out / "state.json").read_text())

    def test_a_damaged_companion_is_recorded_and_stops_nothing(self):
        (self.home / "ogremote-ingest/.git").mkdir(parents=True); self.collect()
        self.assertIn("histories of ogremote-ingest", (self.out / "state.json").read_text())
        done = self.state("logins"); self.assertEqual((done.returncode, done.stdout), (0, "syndicated-ingest/social/session.txt\0"))
        self.assertIn("ogremote-ingest", done.stderr)

    def test_restore_adds_what_is_absent_and_overwrites_nothing(self):
        self.collect(); r = self.home / "syndicated-ingest"
        (r / "show/state.json").unlink(); (r / "show/downloaded.json").write_text("newer")
        (self.units / "odd-name-poll.timer").unlink(); (self.units / "a.timer.d/20-mine.conf").write_text("mine")
        done = self.state("restore", "--state", str(self.out)); self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual((r / "show/state.json").read_text(), "show/state.json")
        self.assertEqual((r / "show/downloaded.json").read_text(), "newer")
        self.assertTrue((self.units / "odd-name-poll.timer").is_file())
        self.assertEqual((self.units / "a.timer.d/20-mine.conf").read_text(), "mine")

    def test_units_naming_another_home_are_not_installed(self):
        self.collect(); (self.units / "odd-name-poll.timer").unlink()
        other = self.tmp / "other"; other.mkdir()
        self.assertIn("not installed", self.state("restore", "--state", str(self.out), home=other).stdout)
        self.assertFalse((self.units / "odd-name-poll.timer").exists())

    def test_report_names_what_was_enabled_and_is_missing(self):
        self.collect(); (self.out / "enabled.txt").write_text("odd-name-poll.timer\n"); (self.units / "odd-name-poll.timer").unlink()
        done = self.state("report", "--state", str(self.out))
        self.assertEqual(done.returncode, 3); self.assertIn("no unit file here:\n  odd-name-poll.timer", done.stdout)

    def test_host_key_is_added_once(self):
        self.collect(); (self.out / "backup_known_host.txt").write_text("backup.example.invalid ssh-ed25519 AAAA\n")
        self.write(self.home / ".ssh/known_hosts", "other ssh-rsa BBBB")
        for _ in range(2): self.state("restore", "--state", str(self.out))
        self.assertEqual((self.home / ".ssh/known_hosts").read_text(), "other ssh-rsa BBBB\nbackup.example.invalid ssh-ed25519 AAAA\n")


class RecoveryBundleTests(Base):
    def setUp(self):
        super().setUp()
        self.repos = {"PROJECT_DIR": self.repo(self.tmp / "app"), "SYNDICATED_DIR": self.repo(self.home / "syndicated-ingest"),
                      "OGREMOTE_DIR": self.repo(self.home / "ogremote-ingest")}

    def embed(self):
        return subprocess.run([str(REPO / "deploy/embed_recovery_bundles.sh"), str(self.out)], capture_output=True, text=True,
                              env={**os.environ, "HOME": str(self.home), **{k: str(v) for k, v in self.repos.items()}})

    def test_bundles_restore_the_commit_without_other_branches(self):
        app = self.repos["PROJECT_DIR"]; git(app, "branch", "private-work"); done = self.embed()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual({p.name for p in self.out.iterdir()}, {"IsadoraAir.bundle", "syndicated-ingest.bundle", "ogremote-ingest.bundle", "recovery-manifest.json", "SHA256SUMS"})
        subprocess.run(["sha256sum", "-c", "--quiet", "SHA256SUMS"], cwd=self.out, check=True)
        git(self.tmp, "clone", "-q", str(self.out / "IsadoraAir.bundle"), "clone")
        self.assertEqual(git(self.tmp / "clone", "rev-parse", "origin/main"), git(app, "rev-parse", "HEAD"))
        self.assertNotIn("private-work", git(self.tmp, "bundle", "list-heads", str(self.out / "IsadoraAir.bundle")))

    def test_changed_or_missing_repository_is_reported_and_leaves_nothing(self):
        (self.repos["OGREMOTE_DIR"] / "code.py").write_text("changed"); done = self.embed()
        self.assertEqual((done.returncode, done.stdout), (3, "REASON: tracked files of ogremote-ingest are changed\n")); self.assertFalse(self.out.exists())
        shutil.rmtree(self.repos["OGREMOTE_DIR"]); self.assertEqual(self.embed().returncode, 3)


class IgnoredRuntimeFileTests(Base):
    def test_ignored_files_come_back_and_others_are_named(self):
        source = self.repo(self.tmp / "app")
        for name in ("sounds/horn.wav", ".env", "stray.txt", "legacy/old.py"): self.write(source / name, name)
        (source / "code.py").write_text("changed in the archive")
        target = self.tmp / "new"; git(self.tmp, "clone", "-q", str(source), str(target))
        with tarfile.open(self.tmp / "app.tar.gz", "w:gz") as t: t.add(source, "app", filter=lambda m: None if "/.git/" in m.name + "/" else m)
        with open(self.tmp / "app.tar.gz", "rb") as f:
            done = subprocess.run([sys.executable, "-I", str(REPO / "deploy/restore/ignored_runtime_files.py"), str(target)], stdin=f, capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual((target / "sounds/horn.wav").read_text(), "sounds/horn.wav")
        self.assertEqual((target / "code.py").read_text(), "x = 1\n")
        self.assertFalse((target / ".env").exists() or (target / "stray.txt").exists() or (target / "legacy").exists())
        self.assertIn("NOT put back: stray.txt", done.stdout)
