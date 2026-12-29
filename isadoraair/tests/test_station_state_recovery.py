"""What a backup carries beyond Git and the database, and what a restore does with it. Invented names only."""
import io, json, os, shutil, signal, subprocess, sys, tarfile, tempfile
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
        git(path, "add", "code.py", ".gitignore"); git(path, "commit", "-qm", "c"); self.publish(path)
        return path

    def publish(self, path):
        git(path, "update-ref", "refs/remotes/origin/main", "HEAD")

    def state(self, *args, home=None):
        return subprocess.run([sys.executable, "-I", str(STATE), *args, "--home", str(home or self.home), "--unit-dir", str(self.units),
                               "--project", str(self.tmp / "app"), *(("--archive-id", "a" * 64, "--journal", str(self.tmp / "journal"))
                               if args[0] in ("restore", "units") else ())], capture_output=True, text=args[0] != "sealed")

    def write(self, path, text="x"):
        path.parent.mkdir(parents=True, exist_ok=True); path.write_text(text); return path


MARK = "SYNTHETIC-SECRET"


class StationStateTests(Base):
    def collect(self, *more):
        r = self.repo(self.home / "syndicated-ingest")
        for name in ("show/state.json", "show/downloaded.json"):
            self.write(r / name, json.dumps({"last_episode": name}))
        for name in ("show/get.log", "show/old.bak", "venv/x.json", "social/session.txt", "birds/The-Secret-Life.mp3"):
            self.write(r / name, name)
        self.write(self.units / "odd-name-poll.timer", "[Timer]\n"); self.write(self.units / "a.timer.d/20-mine.conf", "[Timer]\nOnCalendar=hourly\n")
        self.write(self.units / "a.timer.d/05-update-hold.conf"); (self.units / "linked.service").symlink_to("/dev/null")
        return self.collected(*more)

    def collected(self, *more):
        done = self.state("collect", "--output", str(self.out), *more); self.assertEqual(done.returncode, 0, done.stderr); self.said = done.stdout
        return {str(p.relative_to(self.out)) for p in self.out.rglob("*") if p.is_file()}

    def sealed(self):
        done = self.state("sealed"); self.assertEqual(done.returncode, 0, done.stderr); self.complaint = done.stderr.decode()
        if not done.stdout:
            return {}
        with tarfile.open(fileobj=io.BytesIO(done.stdout)) as t:
            return {m.name: t.extractfile(m).read().decode() for m in t.getmembers()}

    def assertNoSecretInPlain(self):
        for path in self.out.rglob("*"):
            if path.is_file():
                self.assertNotIn(MARK, path.read_text(errors="replace"), path)

    def test_collects_units_of_any_name_and_histories(self):
        got = self.collect()
        self.assertLessEqual({"units/odd-name-poll.timer", "units/a.timer.d/20-mine.conf", "companions/syndicated-ingest/show/state.json",
                              "companions/syndicated-ingest/show/downloaded.json"}, got)
        self.assertFalse([n for n in got if any(w in n for w in ("hold", "linked", ".log", ".bak", "venv", "session", ".mp3"))])

    def test_a_harmless_name_or_a_misleading_one_does_not_decide(self):
        r = self.repo(self.home / "ogremote-ingest")
        for name in ("login.json", "notes.txt", "helper.py", "private/data.txt", "credentials/state.json", "show/more.json"):
            self.write(r / name, json.dumps({"password": MARK}))
        self.write(r / "show/state.json", json.dumps({"history": [{"deep": {"api_token": MARK}}]}))
        self.write(r / "a/state.json", json.dumps({"url": f"https://user:{MARK}@example.invalid/x"}))
        self.write(r / "b/state.json", json.dumps({"url": f"https://example.invalid/x?sig={MARK}"}))
        self.write(r / "c/state.json", "{broken " + MARK); self.write(r / "data/last_batch.json", '{"count": 3}')
        got = self.collected("--encryption", "on"); self.assertNoSecretInPlain()
        self.assertEqual({n for n in got if n.startswith("companions/")}, {"companions/ogremote-ingest/data/last_batch.json"})
        kept = self.sealed()
        self.assertEqual({n for n, text in kept.items() if MARK in text}, {f"ogremote-ingest/{n}" for n in (
            "login.json", "notes.txt", "helper.py", "private/data.txt", "credentials/state.json", "show/more.json", "show/state.json",
            "a/state.json", "b/state.json", "c/state.json")})
        self.assertNotIn("ogremote-ingest/data/last_batch.json", kept)
        self.assertIn("ogremote-ingest/login.json: not a known history; encrypted part only", (self.out / "state.json").read_text())

    def test_units_that_may_hold_a_secret_are_sealed_whole(self):
        bad = {"env.service": f"[Service]\nEnvironment=API_TOKEN={MARK}\n", "quoted.service": f"[Service]\nEnvironment=\"PATH=/bin\" 'ODD={MARK}'\n",
               "flag.service": f"[Service]\nExecStart=/usr/bin/x --password {MARK}\n", "short.service": "[Service]\nExecStart=/usr/bin/x -p swordfish\n",
               "shell.service": f"[Service]\nExecStart=/bin/sh -c 'x {MARK}'\n", "odd.service": f"[Service]\nExecStart=/usr/bin/x {MARK}\n",
               "url.service": f"[Service]\nExecStart=/usr/bin/x https://u:{MARK}@example.invalid/\n", "set.service": f"[Service]\nSetCredential=x:{MARK}\n",
               "folded.service": f"[Service]\nEnvironment=\\\nKEY={MARK}\n", "x.service.d/10-a.conf": f"[Service]\nEnvironment=STREAM_PW={MARK}\n",
               "stdin.service": f"[Service]\nStandardInputText={MARK}\n", "strange.service": MARK}
        for name, text in bad.items():
            self.write(self.units / name, text)
        fine = "[Unit]\nAfter=network.target\n[Service]\nUser=op\nEnvironment=PYTHONUNBUFFERED=1\nEnvironmentFile=/home/op/.x.cred\nExecStart=/a/venv/bin/python /a/get.py --show morning\n"
        self.write(self.units / "fine.service", fine)
        got = self.collected("--encryption", "on"); self.assertNoSecretInPlain()
        self.assertEqual({n for n in got if n.startswith("units/")}, {"units/fine.service"}); self.assertEqual((self.out / "units/fine.service").read_text(), fine)
        self.assertEqual(self.sealed(), {f"station-private/units/{n}": t for n, t in bad.items()})

    def test_a_doubtful_comment_costs_the_comment_not_the_unit(self):
        text = f"[Unit]\nDescription=Show, login {MARK}\n[Service]\n# password is {MARK}\n# runs nightly\nExecStart=/usr/bin/true\n"
        self.write(self.units / "a.service", text); self.collected("--encryption", "on"); self.assertNoSecretInPlain()
        self.assertEqual((self.out / "units/a.service").read_text(), "[Unit]\n[Service]\n# runs nightly\nExecStart=/usr/bin/true\n")
        self.assertEqual(self.sealed(), {"station-private/units/a.service": text}); self.assertIn('"abridged": [\n  "a.service"', (self.out / "state.json").read_text())

    def test_a_published_file_of_isadoraair_is_plain_a_private_one_is_not(self):
        app = self.repo(self.tmp / "app"); text = "[Service]\nExecStart=/bin/sh -c 'published'\n"
        self.write(app / "x.service", text); git(app, "add", "x.service"); git(app, "commit", "-qm", "unit"); self.write(self.units / "x.service", text)
        self.assertNotIn("units/x.service", self.collected()); self.publish(app); self.assertIn("units/x.service", self.collected())

    def test_crontabs(self):
        sys.path.insert(0, str(STATE.parent)); self.addCleanup(sys.path.remove, str(STATE.parent)); import plain_contents
        for line in ("17 4 * * * /home/op/run.sh >> /home/op/x.log 2>&1", "@reboot /usr/bin/true", "PATH=/usr/bin:/bin", "5 * * * * cd /a && /a/run.py --quiet"):
            self.assertEqual(plain_contents.crontab(line + "\n"), line + "\n", line)
        for line in (f"API_KEY={MARK}", f"1 * * * * TOKEN={MARK} /a/run", f"1 * * * * curl -u me:{MARK} https://example.invalid/", f"1 * * * * /a/run --secret={MARK}",
                     "1 * * * * sshpass -p swordfish ssh host", f"1 * * * * /a/run {MARK}", f"MAILTO=x@example.invalid\n@daily /a/run; echo {MARK}", "nonsense"):
            self.assertIsNone(plain_contents.crontab(line + "\n"), line)
        for line in ("Environment=HOME=Zq7x9Secr", "Environment=PATH=/bin:Zq7x9Secr", "ExecStart=/x HOME=Zq7x9Secr", "ExecStart=/x --passes swordfish"):
            self.assertIsNone(plain_contents.unit(f"[Service]\n{line}\n"), line)
        self.assertEqual(plain_contents.unit("[Unit]\n# Zq7x9Secr\nDescription=Zq7x9Secr\n"), "[Unit]\n")
        self.assertFalse(plain_contents.history('{"sid": "x"}'))
        self.assertEqual(plain_contents.crontab(f"# token {MARK}\n@daily /a/run\n"), "@daily /a/run\n")

    def test_a_secret_bearing_crontab_is_sealed(self):
        tools = self.tmp / "bin"; crontab = self.write(tools / "crontab", f"#!/bin/sh\necho '1 * * * * TOKEN={MARK} /a/run'\n"); crontab.chmod(0o755)
        before = os.environ["PATH"]; os.environ["PATH"] = f"{tools}:{before}"; self.addCleanup(os.environ.__setitem__, "PATH", before)
        self.assertNotIn("crontab.txt", self.collected("--encryption", "on")); self.assertNoSecretInPlain()
        self.assertEqual(self.sealed(), {"station-private/crontab.txt": f"1 * * * * TOKEN={MARK} /a/run\n"})

    def test_without_encryption_what_is_not_kept_is_said(self):
        self.collect(); line = "syndicated-ingest/social/session.txt: not a known history; NOT in this backup: encryption is not set up"
        self.assertIn(line, self.said); self.assertIn(line, (self.out / "state.json").read_text())

    def test_a_damaged_companion_is_recorded_and_stops_nothing(self):
        (self.home / "ogremote-ingest/.git").mkdir(parents=True); self.collect()
        self.assertIn("histories of ogremote-ingest", (self.out / "state.json").read_text())
        self.assertEqual(set(self.sealed()), {"syndicated-ingest/social/session.txt", "syndicated-ingest/show/old.bak"}); self.assertIn("ogremote-ingest", self.complaint)

    def test_restore_adds_what_is_absent_and_overwrites_nothing(self):
        self.collect(); r = self.home / "syndicated-ingest"; whole = (r / "show/state.json").read_text()
        (r / "show/state.json").unlink(); (self.units / "odd-name-poll.timer").unlink(); (self.units / "a.timer.d/20-mine.conf").write_text("mine")
        done = self.state("restore", "--state", str(self.out)); self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual((r / "show/state.json").read_text(), whole); self.assertIn("1 history files put back, 1 already there and complete", done.stdout)
        done = self.state("units", "--state", str(self.out)); self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertTrue((self.units / "odd-name-poll.timer").is_file())
        self.assertEqual((self.units / "a.timer.d/20-mine.conf").read_text(), "mine")

    def test_histories_that_differ(self):
        self.collect(); r = self.home / "syndicated-ingest/show"; whole = (r / "state.json").read_text(); run = lambda: self.state("restore", "--state", str(self.out))
        for found in (whole[:5], "", "x" * len(whole), "an operator's own, and longer than the archive's"):      # nobody knows whose
            (r / "state.json").write_text(found); done = run()
            self.assertEqual((done.returncode, (r / "state.json").read_text()), (4, found)); self.assertIn("show/state.json: CONFLICT", done.stdout)
        (r / "state.json").unlink(); self.assertEqual(run().returncode, 0)
        for damage in (whole[:5], ""):                                                                         # known to be ours
            (r / "state.json").write_text(damage); done = run()
            self.assertEqual((done.returncode, (r / "state.json").read_text()), (0, whole)); self.assertIn("was incomplete, put back whole", done.stdout)
        kept = (r / "state.json").stat(); (r / "state.json").write_text("0" * len(whole)); os.utime(r / "state.json", ns=(kept.st_mtime_ns,) * 2)
        self.assertEqual((run().returncode, (r / "state.json").read_text()), (0, whole))                         # nobody wrote it, yet it differs
        (r / "state.json").write_text('{"last_episode": "newer"}'); done = run()
        self.assertEqual((done.returncode, (r / "state.json").read_text()), (0, '{"last_episode": "newer"}')); self.assertIn("changed since", done.stdout)

    def test_a_link_out_of_the_companion_is_not_followed(self):
        self.collect(); r = self.home / "syndicated-ingest"; shutil.rmtree(r / "show"); away = self.tmp / "away"; away.mkdir(); (r / "show").symlink_to(away)
        self.assertEqual(self.state("restore", "--state", str(self.out)).returncode, 4); self.assertEqual(list(away.iterdir()), [])

    def test_histories_without_a_checkout_are_not_called_restored(self):
        self.collect(); done = self.state("restore", "--state", str(self.out), home=self.tmp / "other"); self.assertEqual(done.returncode, 4); self.assertIn("NOT PUT BACK", done.stdout)

    def test_an_incomplete_unit_is_named(self):
        self.collect(); (self.units / "a.timer.d/20-mine.conf").write_text("[Tim"); done = self.state("units", "--state", str(self.out))
        self.assertEqual(done.returncode, 4); self.assertIn("a.timer.d/20-mine.conf is incomplete here", done.stdout)

    def test_decrypted_units_are_installed_as_they_were(self):
        text = "[Service]\nExecStart=/bin/sh -c 'x'\n"; self.write(self.units / "s.service", text); self.collected()
        (self.units / "s.service").unlink(); self.write(self.home / "station-private/units/s.service", text)
        self.assertEqual(self.state("units", "--state", str(self.out)).returncode, 0); self.assertEqual((self.units / "s.service").read_text(), text)

    def test_units_naming_another_home_are_not_installed(self):
        self.collect(); (self.units / "odd-name-poll.timer").unlink()
        other = self.tmp / "other"; other.mkdir()
        self.assertIn("not installed", self.state("units", "--state", str(self.out), home=other).stdout)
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

    def test_unpublished_work_never_enters_a_bundle(self):
        r = self.repos["SYNDICATED_DIR"]; reason = "REASON: {} of syndicated-ingest is not part of its published main\n"
        git(r, "tag", "private-tag", git(r, "commit-tree", "HEAD^{tree}", "-m", "secret")); self.assertEqual(self.embed().returncode, 0)
        self.assertNotIn("private-tag", git(self.tmp, "bundle", "list-heads", str(self.out / "syndicated-ingest.bundle"))); shutil.rmtree(self.out)
        git(r, "checkout", "-qb", "work"); git(r, "commit", "-q", "--allow-empty", "-m", "w"); done = self.embed()
        self.assertEqual((done.returncode, done.stdout, self.out.exists()), (3, reason.format("HEAD"), False))
        git(r, "checkout", "-q", "main"); git(r, "merge", "-q", "work"); self.assertEqual(self.embed().returncode, 3)
        git(r, "checkout", "-q", "--detach", "HEAD~1"); self.assertEqual(self.embed().stdout, reason.format("main"))
        git(r, "update-ref", "-d", "refs/remotes/origin/main"); self.assertEqual(self.embed().returncode, 3)

    def test_changed_or_missing_repository_is_reported_and_leaves_nothing(self):
        (self.repos["OGREMOTE_DIR"] / "code.py").write_text("changed"); done = self.embed()
        self.assertEqual((done.returncode, done.stdout), (3, "REASON: tracked files of ogremote-ingest are changed\n")); self.assertFalse(self.out.exists())
        shutil.rmtree(self.repos["OGREMOTE_DIR"]); self.assertEqual(self.embed().returncode, 3)


KILLER = """import os, runpy, signal, sys
point, script = sys.argv[1], sys.argv[2]; sys.argv = sys.argv[2:]
die = lambda *a, **k: os.killpg(0, signal.SIGKILL)
if point == "half-written": os.fchmod = lambda fd, mode: (os.ftruncate(fd, os.fstat(fd).st_size // 2), die())
if point == "before-its-name": os.link = die
if point == "just-named": link = os.link; os.link = lambda *a: (link(*a), die())
runpy.run_path(script, run_name="__main__")
"""
POINTS = ("half-written", "before-its-name", "just-named")


class IgnoredRuntimeFileTests(Base):
    def setUp(self):
        super().setUp(); self.source = self.repo(self.tmp / "app"); self.target = self.tmp / "new"; self.killer = self.write(self.tmp / "killer.py", KILLER)
        for name in ("sounds/horn.wav", ".env", "stray.txt", "legacy/old.py"): self.write(self.source / name, name)
        (self.source / "code.py").write_text("changed in the archive")
        git(self.tmp, "clone", "-q", str(self.source), str(self.target)); self.horn = self.target / "sounds/horn.wav"
        with tarfile.open(self.tmp / "app.tar.gz", "w:gz") as t: t.add(self.source, "app", filter=lambda m: None if "/.git/" in m.name + "/" else m)

    def run_it(self, point=None, archive="b"):
        script = [str(REPO / "deploy/restore/ignored_runtime_files.py"), str(self.target), "--archive-id", archive * 64, "--journal", str(self.tmp / "journal")]
        with open(self.tmp / "app.tar.gz", "rb") as f:
            return subprocess.run([sys.executable, "-I", *([str(self.killer), point] if point else []), *script], stdin=f, capture_output=True, text=True, start_new_session=True)

    def test_ignored_files_come_back_and_others_are_named(self):
        done = self.run_it(); target = self.target
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.horn.read_text(), "sounds/horn.wav")
        self.assertEqual((target / "code.py").read_text(), "x = 1\n")
        self.assertFalse((target / ".env").exists() or (target / "stray.txt").exists() or (target / "legacy").exists())
        self.assertIn("NOT put back: stray.txt", done.stdout)
        self.assertEqual([p.name for p in self.horn.parent.iterdir()], ["horn.wav"])

    def test_an_interrupted_run_leaves_nothing_that_looks_finished_and_can_be_repeated(self):
        for point in POINTS:
            with self.subTest(point):
                shutil.rmtree(self.target / "sounds", ignore_errors=True); (self.tmp / "journal").unlink(missing_ok=True)
                self.assertEqual(self.run_it(point).returncode, -signal.SIGKILL)
                self.assertEqual(self.horn.exists(), point == "just-named")
                if self.horn.exists(): self.assertEqual(self.horn.read_text(), "sounds/horn.wav")
                done = self.run_it(); self.assertEqual(done.returncode, 0, done.stdout + done.stderr); self.assertEqual(self.horn.read_text(), "sounds/horn.wav")
                self.assertEqual([p.name for p in self.horn.parent.iterdir()], ["horn.wav"])

    def test_a_file_that_differs(self):
        for found in ("sound", "", "SOUNDS/HORN.WAV", "an operator's own, longer than the archive's"):
            self.write(self.horn, found); done = self.run_it()
            self.assertEqual((done.returncode, self.horn.read_text()), (4, found)); self.assertIn("CONFLICT", done.stdout); self.assertIn("sounds/horn.wav", done.stdout)
        self.horn.unlink(); self.assertEqual(self.run_it().returncode, 0); self.horn.write_text("sound")
        self.assertEqual(self.run_it(archive="c").returncode, 4)                       # put back by the restore of another archive
        done = self.run_it(); self.assertEqual((done.returncode, self.horn.read_text()), (0, "sounds/horn.wav")); self.assertIn("was incomplete", done.stdout)
        self.assertEqual(self.run_it().stdout.count("horn"), 0)                          # complete: nothing to say

    def test_a_journal_cut_off_in_a_line_is_still_read(self):
        self.assertEqual(self.run_it().returncode, 0)
        with open(self.tmp / "journal", "a") as j: j.write('{"operation": "bb')
        self.horn.write_text("sound"); self.assertEqual(self.run_it().returncode, 0); self.assertEqual(self.horn.read_text(), "sounds/horn.wav")


MANAGE = """import json, os, sys
a = sys.argv[1:]; root = a[a.index("--base-root") + 1] if "--base-root" in a else ""
place = os.path.join(root, "payloads", a[a.index("--payload-id") + 1]) if "--payload-id" in a else os.path.join(root, "current") if root else a[1]
if a[0] == "check_restored_paths": sys.exit(0)
try: ok = open(os.path.join(place, "runtime-recovery.json")).read() == "valid"
except OSError: ok = False
if not ok: sys.exit("CommandError: recovery payload failed validation")
if a[0].startswith("prepare"):
    if os.environ.get("NO_ACTIVATION"): sys.exit("CommandError: not selected")
    os.symlink(os.path.join("payloads", os.path.basename(place)), os.path.join(root, "current"))
"""
SUDO = """#!/bin/bash
# No privileges here: root ownership is dropped, everything else is run as it is written.
if [ -n "${KILL_SUDO:-}" ] && [[ "$*" == *"$KILL_SUDO"* ]]; then
  if [ -n "${SPOIL:-}" ]; then : > "$(find "$SPOIL" -name runtime-recovery.json | head -1)"; fi; kill -KILL 0
fi
args=(); while [ $# -gt 0 ]; do case "$1" in -o|-g) shift 2;; *) args+=("$1"); shift;; esac; done; exec "${args[@]}"
"""
PYTHON = """#!/bin/bash
if [ -n "${KILL_AT:-}" ]; then for a in "$@"; do case "$a" in */station_state.py) [[ " $* " == *" $KILL_IN "* ]] && exec REAL KILLER "$KILL_AT" "$@";; esac; done; fi
exec REAL "$@"
"""


class FinishRecoveryTests(Base):
    """The real finish_recovery.sh with its real helpers. Django's commands and sudo are stand-ins; the rehearsals use the real ones."""
    def setUp(self):
        super().setUp(); self.root = self.tmp / "root"; self.payloads = self.tmp / "runtime-recovery"; self.runtime = self.tmp / "runtime-state.json"; tools = self.tmp / "bin"
        killer = self.write(self.tmp / "killer.py", KILLER); python = PYTHON.replace("REAL", sys.executable).replace("KILLER", str(killer))
        for name, text in (("sudo", SUDO), ("python3", python), ("systemctl", "#!/bin/sh\nexit 0\n"), ("sshpass", "#!/bin/sh\n"), ("crontab", "#!/bin/sh\nexit 1\n")):
            self.write(tools / name, text).chmod(0o755)
        self.write(self.root / "manage.py", MANAGE); (self.root / "venv/bin").mkdir(parents=True); (self.root / "venv/bin/python").symlink_to(tools / "python3")
        self.write(self.home / ".iasboxbu.cred"); self.write(self.home / ".ssh/known_hosts", "k\n"); self.updater(17)
        self.env = {**os.environ, "HOME": str(self.home), "PATH": f"{tools}:{os.environ['PATH']}", "ISA_ROOT": str(self.root), "RECOVERY_PAYLOAD_ROOT": str(self.payloads),
                    "UPDATER_RUNTIME_STATE": str(self.runtime), "STATION_UNIT_DIR": str(self.units)}
        r = self.repo(self.home / "syndicated-ingest"); self.history = self.write(r / "show/state.json", '{"last_episode": 7}'); self.unit = self.write(self.units / "odd.timer", "[Timer]\nOnCalendar=hourly\n")

    def updater(self, generation, digest="d" * 64):
        self.runtime.write_text(json.dumps({"active_generation": generation, "active_descriptor_sha256": digest}))

    def archive(self, payload="valid", generation=17, described=True, histories=True):
        a = self.tmp / "a"; shutil.rmtree(a, ignore_errors=True); a.mkdir(); os.chmod(a, 0o755)
        if histories:
            shutil.rmtree(self.out, ignore_errors=True); self.assertEqual(self.state("collect", "--output", str(self.out)).returncode, 0); shutil.copytree(self.out, a / "station-state")
        if payload is not None:
            self.write(a / "runtime-recovery/runtime-recovery.json", payload)
            self.write(a / "runtime-recovery/protected-updater/restore-manifest.json", json.dumps({"active": {"generation": generation, "descriptor_sha256": "d" * 64}}))
            for p in (a / "runtime-recovery").rglob("*"): p.chmod(0o755 if p.is_dir() else 0o644)
            (a / "runtime-recovery").chmod(0o755)
        have = payload is not None
        if described:
            self.write(a / "runtime-recovery-archive.json", described if isinstance(described, str) else json.dumps({
                "schema_version": 1, "backup_script_version": "3.5.0", "archive_format_version": "3.0.0" if have else "2.1.0",
                "recovery_class": "self_contained_v3" if have else "legacy_non_self_contained", "payload_included": have, "payload_id": "p1" if have else None,
                "payload_schema_version": 2 if have else None, "product_contract_sha256": "e" * 64 if have else None, "included_components": ["protected_updater"] if have else [],
                "required_components": ["protected_updater"] if have else [], "policy_satisfied": True if have else None, "piper_freshness": "current" if have else None}))
        self.backup = self.tmp / "backup.tar.gz"
        with tarfile.open(self.backup, "w:gz") as t: t.add(a, ".")

    def finish(self, **env):
        done = subprocess.run(["bash", str(REPO / "deploy/finish_recovery.sh"), str(self.backup)], env={**self.env, **env}, capture_output=True, text=True, start_new_session=True)
        self.said = done.stdout + done.stderr; return done.returncode

    def selected(self):
        return os.readlink(self.payloads / "current") if os.path.lexists(self.payloads / "current") else None

    def test_everything_comes_back(self):
        self.archive(); self.history.unlink(); self.unit.unlink()
        self.assertEqual(self.finish(), 0, self.said); self.assertEqual(self.selected(), "payloads/p1"); self.assertIn("p1 is installed, valid", self.said)
        self.assertTrue(self.history.exists() and self.unit.exists()); self.assertIn("make a backup? ===\n  yes", self.said)
        self.assertEqual(self.finish(), 0, self.said); self.assertIn("already selected, valid", self.said)

    def test_interrupted_while_it_puts_files_back(self):
        whole = {p: p.read_text() for p in (self.history, self.unit)}; self.archive()
        for kind, path in (("restore", self.history), ("units", self.unit)):
            for point in POINTS:
                with self.subTest(kind=kind, point=point):
                    shutil.rmtree(self.home / ".local", ignore_errors=True); path.unlink(missing_ok=True)
                    self.assertEqual(self.finish(KILL_AT=point, KILL_IN=kind), -signal.SIGKILL, self.said); self.assertNotIn("Result", self.said)
                    self.assertTrue(not path.exists() if point != "just-named" else path.read_text() == whole[path])
                    self.assertEqual(self.finish(), 0, self.said); self.assertEqual(path.read_text(), whole[path]); self.assertEqual([p.name for p in path.parent.iterdir()], [path.name])

    def test_interrupted_while_it_installs_the_payload(self):
        self.archive()
        for at, spoil in (("payloads/.incoming-p1", ""), ("mv -T", ""), ("mv -T", str(self.payloads)), ("--activate", "")):
            with self.subTest(at=at, spoil=bool(spoil)):
                shutil.rmtree(self.payloads, ignore_errors=True); self.assertEqual(self.finish(KILL_SUDO=at, SPOIL=spoil), -signal.SIGKILL, self.said); self.assertIsNone(self.selected())
                self.assertEqual(self.finish(), 0, self.said); self.assertEqual(self.selected(), "payloads/p1"); self.assertEqual([p.name for p in (self.payloads / "payloads").iterdir()], ["p1"])

    def test_a_payload_that_does_not_fit_or_is_damaged_is_never_selected(self):
        for what, given, reason in (("of an older updater", {"generation": 16}, "holds updater generation 16, installed is generation 17"), ("damaged", {"payload": "broken"}, "failed validation"),
                                    ("description damaged", {"described": "{"}, "description of its recovery payload is damaged"), ("not described", {"described": False}, "does not describe them")):
            with self.subTest(what):
                shutil.rmtree(self.payloads, ignore_errors=True); self.archive(**given); self.assertEqual(self.finish(), 4, self.said)
                self.assertIsNone(self.selected()); self.assertIn("FAILED", self.said); self.assertIn(reason, self.said); self.assertIn("Result: INCOMPLETE", self.said); self.assertNotIn("  yes\n", self.said)
        shutil.rmtree(self.payloads, ignore_errors=True); self.archive(); self.assertEqual(self.finish(NO_ACTIVATION="1"), 4); self.assertIn("could not be selected", self.said)
        self.updater(17, "f" * 64); self.assertEqual(self.finish(), 4); self.assertIn("of another build", self.said)
        self.runtime.unlink(); self.assertEqual(self.finish(), 4); self.assertIn("cannot be compared", self.said)

    def test_a_payload_that_is_already_selected_is_kept_or_reported_never_replaced(self):
        self.archive(); own = self.payloads / "payloads/own"; self.write(own / "protected-updater/restore-manifest.json", json.dumps({"active": {"generation": 17, "descriptor_sha256": "d" * 64}}))
        self.write(own / "runtime-recovery.json", "valid"); (self.payloads / "current").symlink_to("payloads/own")
        self.assertEqual(self.finish(), 0, self.said); self.updater(18); self.assertEqual(self.finish(), 4); self.updater(17)
        (own / "runtime-recovery.json").write_text("broken"); self.assertEqual(self.finish(), 4); self.assertIn("was not replaced", self.said)
        shutil.rmtree(own); self.assertEqual(self.finish(), 4); self.assertEqual(self.selected(), "payloads/own"); self.assertFalse((self.payloads / "payloads/p1").exists())

    def test_an_archive_without_a_payload_is_a_limitation_not_a_failure(self):
        for described in (True, False):
            self.archive(payload=None, described=described, histories=described); self.assertEqual(self.finish(), 5, self.said)
            self.assertIn("TO DO: this archive has no recovery payload", self.said); self.assertIn("not before a recovery payload is prepared", self.said)

    def test_a_conflicting_history_is_a_failure(self):
        self.archive(); self.history.write_text('{"la'); self.assertEqual(self.finish(), 4); self.assertIn("FAILED: the companions' histories", self.said); self.assertEqual(self.history.read_text(), '{"la')

    def test_only_a_complete_recovery_is_called_pass(self):
        script = (REPO / "deploy/recover_from_backup.sh").read_text(); end = script[script.index("FINISH_EXIT=0"):]; fail = script[script.index("fail() {"):script.index("}\n", script.index("fail() {")) + 2]
        for code, status, words in ((0, 0, "recovery PASS"), (4, 4, "recovery INCOMPLETE"), (1, 4, "recovery INCOMPLETE"), (137, 4, "recovery INCOMPLETE"), (5, 0, "WITHOUT a recovery payload")):
            self.write(self.tmp / "tools/finish_recovery.sh", f"#!/bin/sh\nexit {code}\n").chmod(0o755)
            done = subprocess.run(["bash", "-c", f"set -euo pipefail\n{fail}\nTOOLS={self.tmp}/tools ARCHIVE=x\n{end}"], capture_output=True, text=True); said = done.stdout + done.stderr
            self.assertEqual(done.returncode, status, said); self.assertIn(words, said); self.assertEqual("PASS" in said, code == 0)


class CompanionCheckoutTests(Base):
    def setUp(self):
        super().setUp(); script = (REPO / "deploy/recover_from_backup.sh").read_text(); cut = lambda name: script[script.index(f"{name}() {{"):script.index("\n}\n", script.index(f"{name}() {{")) + 3]
        self.functions = "set -euo pipefail\n" + cut("fail") + cut("intended_commit") + cut("seed_checkout")
        self.source = self.repo(self.tmp / "source"); self.kit = self.tmp / "recovery"; self.kit.mkdir(); git(self.source, "bundle", "create", "-q", str(self.kit / "x.bundle"), "HEAD", "main")
        self.commit = git(self.source, "rev-parse", "HEAD"); self.target = self.home / "x"; self.say(self.commit)

    def say(self, commit):
        (self.kit / "recovery-manifest.json").write_text(json.dumps({"repositories": {"x": {"commit": commit}}}))

    def seed(self):
        return subprocess.run(["bash", "-c", f'{self.functions}RECOVERY_ROOT="$1"; commit="$(intended_commit x)"; seed_checkout "$1/x.bundle" "$2" x "$commit"', "_", str(self.kit), str(self.target)], capture_output=True, text=True)

    def test_only_the_archives_commit_is_resumed(self):
        for _ in range(2): self.assertEqual(self.seed().returncode, 0)
        git(self.target, "remote", "set-url", "origin", "elsewhere"); (self.target / "code.py").write_text("changed"); done = self.seed()
        self.assertEqual(done.returncode, 1); self.assertIn("tracked files are changed", done.stderr); git(self.target, "commit", "-qam", "other"); other = git(self.target, "rev-parse", "HEAD"); done = self.seed()
        self.assertEqual(done.returncode, 1); self.assertIn(f"at commit {other}, but the archive's is {self.commit}", done.stderr)
        self.assertEqual((git(self.target, "rev-parse", "HEAD"), git(self.target, "remote", "get-url", "origin")), (other, "elsewhere"))

    def test_an_archive_that_contradicts_itself_is_refused(self):
        self.say("0" * 40); done = self.seed(); self.assertEqual(done.returncode, 1); self.assertIn("contradicts itself", done.stderr); self.assertFalse(self.target.exists())
