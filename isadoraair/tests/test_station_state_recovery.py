"""What a backup carries beyond Git and the database, and what a restore does with it. Invented names only."""
import hashlib, io, json, os, shutil, signal, subprocess, sys, tarfile, tempfile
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
                               if args[0] in ("restore", "units", "private") else ()), *(("--outcome", str(self.tmp / "outcome")) if args[0] in ("units", "private") else ()), *(("--state", str(self.out)) if args == ("sealed",) and self.out.exists() else ())], capture_output=True, text=args[0] != "sealed", env=getattr(self, "env", None))

    def write(self, path, text="x"):
        path.parent.mkdir(parents=True, exist_ok=True); path.write_text(text); return path


MARK = "SYNTHETIC-SECRET"


class StationStateTests(Base):
    def collect(self, *more):
        r = self.repo(self.home / "syndicated-ingest")
        for name in ("show/state.json", "show/downloaded.json"):
            self.write(r / name, json.dumps({"last_episode": 7, "history": {"7": "2026-01-02"}} if "state" in name else {"latest_filename": name}))
        for name in ("show/get.log", "show/old.bak", "venv/x.json", "social/session.txt", "birds/The-Secret-Life.mp3"):
            self.write(r / name, name)
        self.write(self.units / "odd-name-poll.timer", "[Timer]\n"); self.write(self.units / "a.timer.d/20-mine.conf", "[Timer]\nOnCalendar=hourly\n")
        self.write(self.units / "a.timer.d/05-update-hold.conf"); (self.units / "linked.service").symlink_to("/dev/null")
        return self.collected(*more)

    def collected(self, *more):
        done = self.state("collect", "--output", str(self.out), *more); self.assertEqual(done.returncode, 0, done.stderr); self.said = done.stdout
        return {str(p.relative_to(self.out)) for p in self.out.rglob("*") if p.is_file()}

    def sealed(self):
        done = self.state("sealed"); self.assertEqual(done.returncode, 0 if done.stdout else 3, done.stderr); self.complaint = done.stderr.decode()
        if not done.stdout:
            return {}
        with tarfile.open(fileobj=io.BytesIO(done.stdout)) as t:
            self.assertEqual({(m.name.split("/")[0], m.mode) for m in t.getmembers()}, {("station-private", 0o600), ("station-private", 0o700)})
            return {m.name.removeprefix("station-private/"): t.extractfile(m).read().decode() for m in t.getmembers() if m.isfile() and not m.name.endswith("/contents.json")}

    def assertNoSecretInPlain(self):
        for path in self.out.rglob("*"):
            if path.is_file():
                self.assertNotIn(MARK, path.read_text(errors="replace"), path)

    def test_collects_units_of_any_name_and_histories(self):
        got = self.collect()
        self.assertLessEqual({"units/odd-name-poll.timer", "units/a.timer.d/20-mine.conf", "companions/syndicated-ingest/show/state.json"}, got)
        self.assertNotIn("companions/syndicated-ingest/show/downloaded.json", got)
        self.assertFalse([n for n in got if any(w in n for w in ("hold", "linked", ".log", ".bak", "venv", "session", ".mp3"))])

    def test_a_harmless_name_or_a_misleading_one_does_not_decide(self):
        r = self.repo(self.home / "ogremote-ingest")
        for name in ("login.json", "notes.txt", "helper.py", "private/data.txt", "credentials/state.json", "show/more.json"):
            self.write(r / name, json.dumps({"password": MARK}))
        self.write(r / "show/state.json", json.dumps({"history": [{"deep": {"api_token": MARK}}]}))
        self.write(r / "a/state.json", json.dumps({"url": f"https://user:{MARK}@example.invalid/x"}))
        self.write(r / "b/state.json", json.dumps({"url": f"https://example.invalid/x?sig={MARK}"}))
        self.write(r / "c/state.json", "{broken " + MARK); self.write(r / "d/state_x.json", '{"last_episode": 3}')
        got = self.collected("--encryption", "on"); self.assertNoSecretInPlain()
        self.assertEqual({n for n in got if n.startswith("companions/")}, {"companions/ogremote-ingest/d/state_x.json"})
        kept = self.sealed()
        self.assertEqual({n for n, text in kept.items() if MARK in text}, {f"companions/ogremote-ingest/{n}" for n in (
            "login.json", "notes.txt", "helper.py", "private/data.txt", "credentials/state.json", "show/more.json", "show/state.json",
            "a/state.json", "b/state.json", "c/state.json")})
        self.assertNotIn("companions/ogremote-ingest/d/state_x.json", kept)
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
        self.assertEqual(self.sealed(), {f"units/{n}": t for n, t in bad.items()})

    def test_a_history_is_plain_only_if_every_field_is_known(self):
        sys.path.insert(0, str(STATE.parent)); self.addCleanup(sys.path.remove, str(STATE.parent)); from plain_contents import history
        for fine in ({"last_episode": 7, "last_published_episode": 6}, {"last_episode": "0123", "history": {"0123": "2026-01-02T03:04:05.123456+00:00"}},
                     {"last_episode": "2026-01-02", "history": {"2026-01-02": "2026-01-03T04:05:06Z"}, "sequence_high": 9}, {"last_episode": None, "history": {}}, {}):
            self.assertTrue(history(json.dumps(fine)), fine)
        for bad in ({"last_episode_url": f"https://example.invalid/feed/{MARK}/7.mp3"}, {"last_episode": "https://example.invalid/swordfish/x"}, {"last_episode": "swordfish"},
                    {"last_episode": 12345678901234}, {"last_episode": 1.5}, {"last_episode": True}, {"last_episode": ["7"]}, {"last_episode": "2026-99-99"}, {"last_episode": "\u0661"},
                    {"title": 7}, {"swordfish": 7}, {"history": {"swordfish": "2026-01-02"}}, {"history": {"7": "swordfish"}}, {"history": {"7": {"at": "2026-01-02"}}}, {"history": ["2026-01-02"]}, [7], "7", 7):
            self.assertFalse(history(json.dumps(bad)), bad)
        self.assertFalse(history('{"last_episode": "swordfish", "last_episode": 7}'))          # json keeps only the last one
        self.assertFalse(history('{"history": {"7": "swordfish", "7": "2026-01-02"}}')); self.assertFalse(history('{"last_episode": 7} swordfish'))

    def test_an_address_in_a_history_is_never_plain(self):
        r = self.repo(self.home / "syndicated-ingest"); text = json.dumps({"last_episode_url": f"https://example.invalid/feed/{MARK}/7.mp3"})
        for name in ("a/state.json", "b/downloaded.json", "c/manifest.json"): self.write(r / name, text)
        got = self.collected("--encryption", "on"); self.assertNoSecretInPlain(); self.assertFalse([n for n in got if n.startswith("companions/")])
        self.assertEqual(self.sealed(), {f"companions/syndicated-ingest/{n}": text for n in ("a/state.json", "b/downloaded.json", "c/manifest.json")})
        self.collected(); self.assertNoSecretInPlain(); self.assertIn("a/state.json: holds more than episode numbers and dates; NOT in this backup: encryption is not set up", self.said)

    def test_a_doubtful_comment_costs_the_comment_not_the_unit(self):
        text = f"[Unit]\nDescription=Show, login {MARK}\n[Service]\n# password is {MARK}\n# runs nightly\nExecStart=/usr/bin/true\n"
        self.write(self.units / "a.service", text); self.collected("--encryption", "on"); self.assertNoSecretInPlain()
        self.assertEqual((self.out / "units/a.service").read_text(), "[Unit]\n[Service]\n# runs nightly\nExecStart=/usr/bin/true\n")
        self.assertEqual(self.sealed(), {"units/a.service": text}); self.assertIn('"abridged": [\n  "a.service"', (self.out / "state.json").read_text())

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
        self.assertEqual(plain_contents.crontab(f"# token {MARK}\n@daily /a/run\n"), "@daily /a/run\n")

    def test_a_secret_bearing_crontab_is_sealed(self):
        tools = self.tmp / "bin"; crontab = self.write(tools / "crontab", f"#!/bin/sh\necho '1 * * * * TOKEN={MARK} /a/run'\n"); crontab.chmod(0o755)
        before = os.environ["PATH"]; os.environ["PATH"] = f"{tools}:{before}"; self.addCleanup(os.environ.__setitem__, "PATH", before)
        self.assertNotIn("crontab.txt", self.collected("--encryption", "on")); self.assertNoSecretInPlain()
        self.assertEqual(self.sealed(), {"crontab.txt": f"1 * * * * TOKEN={MARK} /a/run\n"})

    def test_without_encryption_what_is_not_kept_is_said(self):
        self.collect(); line = "syndicated-ingest/social/session.txt: not a known history; NOT in this backup: encryption is not set up"
        self.assertIn(line, self.said); self.assertIn(line, (self.out / "state.json").read_text())

    def test_a_damaged_companion_is_recorded_and_stops_nothing(self):
        (self.home / "ogremote-ingest/.git").mkdir(parents=True); self.collect()
        self.assertIn("histories of ogremote-ingest", (self.out / "state.json").read_text())
        self.assertEqual(set(self.sealed()), {f"companions/syndicated-ingest/{n}" for n in ("social/session.txt", "show/old.bak", "show/downloaded.json")}); self.assertIn("ogremote-ingest", self.complaint)

    def test_restore_adds_what_is_absent_and_overwrites_nothing(self):
        self.collect(); r = self.home / "syndicated-ingest"; whole = (r / "show/state.json").read_text()
        (r / "show/state.json").unlink(); (self.units / "odd-name-poll.timer").unlink(); (self.units / "a.timer.d/20-mine.conf").write_text("mine")
        done = self.state("restore", "--state", str(self.out)); self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual((r / "show/state.json").read_text(), whole); self.assertIn("1 files put back, 0 already there and complete", done.stdout)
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
        self.assertEqual(done.returncode, 4); self.assertIn("a.timer.d/20-mine.conf: CONFLICT, left alone: it is incomplete here", done.stdout)

    def test_decrypted_units_are_installed_as_they_were(self):
        text = "[Service]\nExecStart=/bin/sh -c 'x'\n"; self.write(self.units / "s.service", text); self.collected(); self.unpack(); (self.units / "s.service").unlink()
        self.assertEqual(self.state("units", "--state", str(self.out)).returncode, 0); self.assertEqual((self.units / "s.service").read_text(), text)

    def unpack(self):
        """What an operator does: sealed | age | tar -x, here without age."""
        done = self.state("sealed"); self.assertEqual(done.returncode, 0)
        subprocess.run(["tar", "-x", "-C", str(self.home)], input=done.stdout, check=True)

    def private_station(self):
        unit = self.write(self.units / "s.service", f"[Service]\nEnvironment=API_TOKEN={MARK}\n"); drop = self.write(self.units / "x.service.d/10-a.conf", f"[Service]\nEnvironment=PW={MARK}\n")
        plain = self.write(self.units / "p.timer", "[Timer]\nOnCalendar=hourly\n"); r = self.repo(self.home / "syndicated-ingest")
        login = self.write(r / "social/session.txt", MARK); history = self.write(r / "show/downloaded.json", '{"latest_filename": "x"}')
        for p in (unit, drop, login, history): p.chmod(0o644)
        self.collected("--encryption", "on"); return unit, drop, login, history, plain

    def put_back(self):
        done = [self.state(c, "--state", str(self.out)) for c in ("restore", "units")]; self.said = "".join(d.stdout + d.stderr for d in done); return [d.returncode for d in done]

    def test_what_was_sealed_comes_back_readable_by_its_owner_only(self):
        *private, plain = self.private_station(); whole = {p: p.read_text() for p in private}; self.unpack(); mode = lambda p: p.stat().st_mode & 0o777
        self.assertEqual(mode(self.home / "station-private"), 0o700)
        for p in (*private, plain): p.unlink()
        for _ in range(2):
            self.assertEqual(self.put_back(), [0, 0], self.said)
            self.assertEqual({p: (p.read_text(), mode(p)) for p in private}, {p: (t, 0o600) for p, t in whole.items()}); self.assertEqual(mode(plain), 0o644)
        for p in private: p.write_text(whole[p][:5])                                                    # damaged, known to be ours
        self.assertEqual(self.put_back(), [0, 0], self.said); self.assertEqual({p: (p.read_text(), mode(p)) for p in private}, {p: (t, 0o600) for p, t in whole.items()})

    def test_unpacking_that_was_cut_off_is_not_used(self):
        *private, plain = self.private_station(); done = self.state("sealed").stdout; whole = private[0].read_text()
        for p in (*private, plain): p.unlink()
        with tarfile.open(fileobj=io.BytesIO(done)) as t: first, last = t.getmembers()[2], t.getmembers()[-1]
        for cut in (first.offset, first.offset_data + 5, last.offset_data + 5):
            shutil.rmtree(self.home / "station-private", ignore_errors=True); subprocess.run(["tar", "-x", "-C", str(self.home)], input=done[:cut], capture_output=True)
            self.assertEqual(self.put_back(), [4, 4], (cut, self.said)); self.assertIn("nothing of it was used", self.said); self.assertFalse(any(p.exists() for p in private))
        subprocess.run(["tar", "-x", "-C", str(self.home)], input=done, check=True); self.assertEqual(self.put_back(), [0, 0], self.said); self.assertEqual(private[0].read_text(), whole)

    def test_files_that_are_there_keep_their_permissions(self):
        *private, plain = self.private_station(); self.unpack(); unit, drop, login, history = private
        unit.write_text("mine"); unit.chmod(0o600); login.write_text("mine"); login.chmod(0o600); drop.chmod(0o640)
        self.assertEqual(self.put_back(), [4, 4], self.said)                    # both differ: conflicts
        self.assertEqual([(p.read_text(), p.stat().st_mode & 0o777) for p in (unit, login)], [("mine", 0o600)] * 2); self.assertEqual(drop.stat().st_mode & 0o777, 0o640)
        self.assertIn("s.service: CONFLICT, left alone: it differs from the decrypted one", self.said); self.assertIn("x.service.d/10-a.conf: may hold a login and is readable by others", self.said)
        plain.unlink(); self.assertEqual(self.put_back()[1], 4); plain.write_text("[Ti"); plain.chmod(0o600)      # ours, damaged, narrowed by the operator
        self.assertEqual(self.put_back()[1], 4); self.assertEqual((plain.read_text(), plain.stat().st_mode & 0o777), ("[Timer]\nOnCalendar=hourly\n", 0o600))

    def test_a_unit_without_its_comment_is_no_conflict_after_decryption(self):
        unit = self.write(self.units / "a.service", f"[Service]\n# password is {MARK}\nExecStart=/usr/bin/true\n"); self.collected("--encryption", "on"); self.unpack(); unit.unlink()
        for _ in range(2): self.assertEqual(self.put_back()[1], 0, self.said); self.assertEqual(unit.read_text(), "[Service]\nExecStart=/usr/bin/true\n")

    def test_a_unit_that_is_there_with_or_without_its_comment_is_the_archives(self):
        whole = f"[Service]\n# password is {MARK}\nExecStart=/usr/bin/true\n"; unit = self.write(self.units / "a.service", whole); self.collected("--encryption", "on"); self.unpack()
        for there, code in ((whole, 0), (whole.replace("true", "false"), 4), ("[Service]\nExecStart=/usr/bin/true\n", 0)):
            (self.tmp / "journal").unlink(missing_ok=True); unit.write_text(there); self.assertEqual(self.put_back()[1], code, self.said); self.assertEqual(unit.read_text(), there); self.assertNotIn(MARK, self.said)

    def test_private_units_for_another_home_are_unresolved_until_accepted(self):
        *private, plain = self.private_station(); self.unpack(); unit, drop = private[:2]; other = self.tmp / "other"; other.mkdir(); shutil.move(str(self.home / "station-private"), str(other)); drop.unlink()
        run = lambda *keep: self.state("units", "--state", str(self.out), *(w for k in keep for w in ("--keep-unit", k)), home=other); found = lambda: json.loads((self.tmp / "outcome").read_text())
        done = run(); self.assertEqual(done.returncode, 4, done.stdout); self.assertIn("x.service.d/10-a.conf: NOT INSTALLED", done.stdout); self.assertFalse(drop.exists())
        self.assertEqual((found()["verified"], found()["unresolved"]), (["s.service"], ["x.service.d/10-a.conf"]))
        drop.write_text("adapted"); done = run("x.service.d/10-a.conf"); self.assertEqual(done.returncode, 3, done.stdout); self.assertEqual((found()["accepted"], found()["unresolved"], drop.read_text()), (["x.service.d/10-a.conf"], [], "adapted"))

    def private(self, part="yes"):
        done = self.state("private", "--state", str(self.out), "--record", str(self.tmp / "record"), "--encrypted-part", part); self.said = done.stdout + done.stderr; return done.returncode

    def sealed_station(self):
        """A station's private files, gone from their places and unpacked in the home folder. Returns their targets and the sealed tar."""
        *private, plain = self.private_station(); done = self.state("sealed"); self.assertEqual(done.returncode, 0)
        for p in (*private, plain): p.unlink()
        return private, done.stdout

    def refused(self, private, reason):
        self.assertEqual(self.private(), 4, self.said); self.assertIn(reason, self.said)
        self.assertEqual(self.put_back(), [4, 4], self.said); self.assertIn(reason, self.said); self.assertIn("nothing of it was used", self.said)
        self.assertFalse([p for p in private if os.path.lexists(p)]); self.assertNotIn(MARK, self.said)

    def test_only_the_whole_set_of_this_archive_is_used(self):
        private, tar = self.sealed_station(); folder = self.home / "station-private"; listed = folder / "contents.json"; login = folder / "companions/syndicated-ingest/social/session.txt"
        outside = self.write(self.tmp / "outside", MARK + "-outside")
        def rewritten():        # a list that fits the files, but is not the sealed one
            v = json.loads(listed.read_text()); self.write(folder / "units/extra.service"); v["files"]["units/extra.service"] = "2d711642b726b04401627ca9fbac32f5c8530fb1903cc4db02258717921a4881"; listed.write_text(json.dumps(v))
        def linked_parent(): shutil.move(str(login.parent), str(self.tmp / "moved")); login.parent.symlink_to(self.tmp / "moved")
        def linked_folder(): shutil.move(str(folder), str(self.tmp / "whole")); folder.symlink_to(self.tmp / "whole")
        for what, spoil, reason in (
            ("no list", listed.unlink, "contents.json, is missing"), ("a list cut off", lambda: listed.write_bytes(listed.read_bytes()[:-9]), "damaged or of another archive"),
            ("an empty list", lambda: listed.write_text(""), "damaged or of another archive"), ("another list", rewritten, "damaged or of another archive"),
            ("a file too many", lambda: self.write(folder / "units/extra.service"), "do not belong to it: units/extra.service"), ("a folder too many", lambda: (folder / "units/y.service.d").mkdir(), "do not belong to it: units/y.service.d"),
            ("a file missing", login.unlink, "are missing: companions/syndicated-ingest/social/session.txt"), ("a file damaged", lambda: login.write_text(""), "are damaged: companions/syndicated-ingest/social/session.txt"),
            ("a link for a file", lambda: (login.unlink(), login.symlink_to(outside)), "is a link"), ("a link for the list", lambda: (shutil.copy(listed, self.tmp / "list"), listed.unlink(), listed.symlink_to(self.tmp / "list")), "is a link"),
            ("a link for a folder", linked_parent, "is a link"), ("a link for all of it", linked_folder, "is a link"), ("a pipe", lambda: (login.unlink(), os.mkfifo(login)), "no ordinary file"), ("no folder", lambda: (shutil.rmtree(folder), folder.write_text("")), "no folder")):
            with self.subTest(what):
                for left in (folder, self.tmp / "moved", self.tmp / "whole"): left.unlink() if left.is_symlink() or left.is_file() else shutil.rmtree(left, ignore_errors=True)
                subprocess.run(["tar", "-x", "-C", str(self.home)], input=tar, check=True); self.assertEqual(self.private(), 6, self.said)
                spoil(); self.refused(private, reason)

    def test_the_private_part_of_another_archive_is_not_used(self):
        private, tar = self.sealed_station(); first = self.out.rename(self.tmp / "first"); subprocess.run(["tar", "-x", "-C", str(self.home)], input=tar, check=True)
        self.assertEqual(self.state("restore", "--state", str(first)).returncode, 0); self.assertEqual(self.state("units", "--state", str(first)).returncode, 0)
        self.collected("--encryption", "on"); second = self.state("sealed").stdout              # the same files: still another archive
        for p in private: p.unlink()
        self.refused(private, "of another archive")
        shutil.rmtree(self.home / "station-private"); subprocess.run(["tar", "-x", "-C", str(self.home)], input=second, check=True); self.assertEqual(self.private(), 6, self.said); self.assertEqual(self.put_back(), [0, 0], self.said)
        extra = self.write(self.home / "syndicated-ingest/old/session.txt", MARK); self.collected("--encryption", "on"); third = self.state("sealed").stdout; shutil.rmtree(extra.parent)
        with tarfile.open(fileobj=io.BytesIO(third)) as t: self.assertIn("station-private/companions/syndicated-ingest/old/session.txt", t.getnames())
        self.collected("--encryption", "on"); fourth = self.state("sealed").stdout               # unpacked over an older one: what is left of that is noticed
        for p in (third, fourth): subprocess.run(["tar", "-x", "-C", str(self.home)], input=p, check=True)
        self.assertEqual(self.private(), 4); self.assertIn("do not belong to it: companions/syndicated-ingest/old", self.said)

    def test_names_that_lead_elsewhere_are_refused(self):
        private, tar = self.sealed_station(); self.write(self.tmp / "outside")
        for name in ("../outside", "/etc/passwd", "units/../../outside", "units//s.service", "companions/other/x", "companions/syndicated-ingest", "companions/syndicated-ingest/.git/config", "notes.txt", "units/a/b/c", ""):
            with self.subTest(name):
                shutil.rmtree(self.home / "station-private", ignore_errors=True); subprocess.run(["tar", "-x", "-C", str(self.home)], input=tar, check=True)
                listed = self.home / "station-private/contents.json"; v = json.loads(listed.read_text()); v["files"][name] = "0" * 64; listed.write_text(json.dumps(v))
                info = json.loads((self.out / "state.json").read_text()); info["private"]["contents_sha256"] = hashlib.sha256(listed.read_bytes()).hexdigest(); (self.out / "state.json").write_text(json.dumps(info))
                self.refused(private, "places that are not allowed")

    def test_the_plain_part_says_nothing_about_private_contents(self):
        """The recorded digest changes with every archive, although the files are the same: it cannot be used to guess them."""
        self.private_station(); seen = set()
        for _ in range(2):
            self.assertEqual(self.state("sealed").returncode, 0); info = json.loads((self.out / "state.json").read_text()); self.assertEqual(sorted(info["private"]), ["contents_sha256", "files"]); self.assertEqual(info["private"]["files"], 4); seen.add(info["private"]["contents_sha256"])
        self.assertEqual(len(seen), 2); self.assertNoSecretInPlain()

    def test_a_linked_drop_in_folder_is_not_followed(self):
        private, tar = self.sealed_station(); subprocess.run(["tar", "-x", "-C", str(self.home)], input=tar, check=True); away = self.tmp / "away"; away.mkdir(); (self.units / "x.service.d").rmdir(); (self.units / "x.service.d").symlink_to(away)
        self.assertEqual(self.put_back(), [0, 4], self.said); self.assertEqual(list(away.iterdir()), [])

    def test_archives_of_unpublished_versions_are_not_guessed_at(self):
        private, tar = self.sealed_station(); info = json.loads((self.out / "state.json").read_text()); del info["private"]; info["schema"] = 2; (self.out / "state.json").write_text(json.dumps(info))
        self.assertEqual(self.private(), 4); self.assertIn("unpublished version", self.said); self.assertEqual(self.put_back(), [0, 0], self.said)
        subprocess.run(["tar", "-x", "-C", str(self.home)], input=tar, check=True); self.assertEqual(self.private(), 4); self.assertEqual(self.put_back(), [4, 4], self.said); self.assertFalse(any(p.exists() for p in private))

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

    def archive(self, payload="valid", generation=17, described=True, histories=True, private=False):
        a = self.tmp / "a"; shutil.rmtree(a, ignore_errors=True); a.mkdir(); os.chmod(a, 0o755)
        if histories:
            shutil.rmtree(self.out, ignore_errors=True); self.assertEqual(self.state("collect", "--output", str(self.out)).returncode, 0)
            if private: self.tar = self.state("sealed").stdout; self.assertTrue(self.tar); self.write(a / "recovery-credentials/station_private.cred.age", "invented")
            shutil.copytree(self.out, a / "station-state")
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

    def finish(self, keep=(), **env):
        done = subprocess.run(["bash", str(REPO / "deploy/finish_recovery.sh"), str(self.backup), *(w for k in keep for w in ("--keep-unit", k))], env={**self.env, **env}, capture_output=True, text=True, start_new_session=True)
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

    def test_interrupted_while_it_puts_private_files_back(self):
        unit = self.write(self.units / "s.service", f"[Service]\nEnvironment=API_TOKEN={MARK}\n"); login = self.write(self.home / "syndicated-ingest/social/session.txt", MARK); self.archive(private=True)
        whole = {p: p.read_text() for p in (login, unit)}; self.unpack()
        for kind, path in (("restore", login), ("units", unit)):
            for point in POINTS:
                with self.subTest(kind=kind, point=point):
                    shutil.rmtree(self.home / ".local", ignore_errors=True); path.unlink(missing_ok=True)
                    self.assertEqual(self.finish(KILL_AT=point, KILL_IN=kind), -signal.SIGKILL, self.said)
                    for left in path.parent.iterdir():
                        if left.name.startswith("."): self.assertEqual(left.stat().st_mode & 0o077, 0, left)
                    self.assertEqual(path.exists(), point == "just-named")
                    self.assertEqual(self.finish(), 0, self.said); self.assertEqual((path.read_text(), path.stat().st_mode & 0o777), (whole[path], 0o600))
                    self.assertFalse([p.name for p in path.parent.iterdir() if p.name.startswith(".")])

    def unpack(self, tar=None):
        shutil.rmtree(self.home / "station-private", ignore_errors=True); subprocess.run(["tar", "-x", "-C", str(self.home)], input=self.tar if tar is None else tar, capture_output=True)

    def private_archive(self):
        self.odd = self.write(self.units / "s.service", f"[Service]\nEnvironment=API_TOKEN={MARK}\n"); self.login = self.write(self.home / "syndicated-ingest/social/session.txt", MARK)
        self.whole = {p: p.read_text() for p in (self.odd, self.login)}; self.archive(private=True); self.odd.unlink(); self.login.unlink()

    def assertPrivate(self, there):
        self.assertEqual({p: p.exists() and (p.read_text(), p.stat().st_mode & 0o777) for p in self.whole}, {p: there and (t, 0o600) for p, t in self.whole.items()}, self.said)

    def test_a_private_part_that_is_still_encrypted_is_pending(self):
        self.private_archive(); folder = self.home / "station-private"
        for step in (lambda: None, folder.mkdir):
            step(); self.assertEqual(self.finish(), 6, self.said); self.assertIn("NOT PUT BACK YET, still encrypted in the archive: 2 files", self.said); self.assertIn("TO DO: decrypt recovery-credentials/station_private.cred.age", self.said)
            self.assertIn("Result: PENDING", self.said); self.assertNotIn("Result: complete", self.said); self.assertPrivate(False)
        self.assertIn("it is empty", self.said); self.unpack(); self.assertEqual(self.finish(), 0, self.said); self.assertPrivate(True); self.assertIn("all 2 private files are in place", self.said)

    def test_a_private_part_that_is_not_whole_or_not_its_own_is_incomplete(self):
        self.private_archive(); mine = self.tar; folder = self.home / "station-private"
        for what, spoil in (("no list", lambda: (folder / "contents.json").unlink()), ("a file too many", lambda: self.write(folder / "units/extra.service")), ("cut off", lambda: self.unpack(mine[:1700])),
                            ("cut off before its first file", lambda: (shutil.rmtree(folder), (folder / "units").mkdir(parents=True)))):
            with self.subTest(what):
                self.unpack(); spoil(); self.assertEqual(self.finish(), 4, self.said); self.assertIn("Result: INCOMPLETE", self.said); self.assertPrivate(False); self.assertFalse((self.units / "extra.service").exists())
        for p, t in self.whole.items(): self.write(p, t)
        backup = self.backup.read_bytes(); self.archive(private=True); other = self.tar; self.backup.write_bytes(backup)
        for p in self.whole: p.unlink()
        self.unpack(other); self.assertEqual(self.finish(), 4, self.said); self.assertIn("of another archive", self.said); self.assertPrivate(False)
        self.unpack(mine); self.assertEqual(self.finish(), 0, self.said); self.assertPrivate(True)

    def test_it_can_be_run_again_after_the_decrypted_files_were_deleted(self):
        self.private_archive(); self.unpack(); self.assertEqual(self.finish(), 0, self.said); shutil.rmtree(self.home / "station-private")
        self.login.write_text("renewed since"); self.history.write_text('{"last_episode": 8}')
        for step in (lambda: None, (self.home / "station-private").mkdir):
            step(); self.assertEqual(self.finish(), 0, self.said); self.assertIn("put back and checked by an earlier run", self.said); self.assertIn("Result: complete", self.said)
            self.assertEqual((self.login.read_text(), self.history.read_text()), ("renewed since", '{"last_episode": 8}'))
        for spoil in (self.odd.unlink, lambda: self.odd.write_text("")):
            spoil(); self.assertEqual(self.finish(), 6, self.said); self.assertIn(f"these are gone or empty: {self.odd}", self.said)
        self.odd.unlink(); self.unpack(); self.assertEqual(self.finish(), 0, self.said); self.assertEqual((self.odd.read_text(), self.login.read_text()), (self.whole[self.odd], "renewed since"))
        first = self.backup.read_bytes(); self.archive(private=True); self.assertNotEqual(first, self.backup.read_bytes()); shutil.rmtree(self.home / "station-private")
        self.assertEqual(self.finish(), 6, self.said)                                                   # what was done for one archive does not count for another

    def test_private_files_that_are_there_and_differ(self):
        self.private_archive(); self.unpack(); self.login.write_text("mine")
        self.assertEqual(self.finish(), 4, self.said); self.assertIn("social/session.txt: CONFLICT", self.said); self.assertEqual(self.login.read_text(), "mine"); self.assertFalse((self.home / ".local/state/isadoraair/restored-private.json").exists())

    def differing(self, name="s.service"):
        """A private unit and a drop-in; the one named is there already, with other contents and its own permissions."""
        self.drop = self.write(self.units / "x.service.d/10-a.conf", f"[Service]\nEnvironment=PW={MARK}\n"); text = self.drop.read_text(); self.private_archive(); self.drop.unlink(); self.whole[self.drop] = text
        self.unpack(); self.name = name; self.mine = self.write(self.units / name, "mine"); self.mine.chmod(0o640); self.record = self.home / ".local/state/isadoraair/restored-private.json"

    def assertMine(self):
        self.assertEqual((self.mine.read_text(), self.mine.stat().st_mode & 0o777), ("mine", 0o640)); self.assertNotIn(MARK, self.said)

    def assertUnresolved(self):
        self.assertEqual(self.finish(), 4, self.said); self.assertIn("Result: INCOMPLETE", self.said); self.assertIn(self.name, self.said); self.assertFalse(self.record.exists()); self.assertMine()

    def test_an_identical_private_unit_is_verified(self):
        self.private_archive(); self.unpack(); self.odd.write_text(self.whole[self.odd]); self.odd.chmod(0o640)
        self.assertEqual(self.finish(), 0, self.said); self.assertEqual(self.odd.stat().st_mode & 0o777, 0o640); shutil.rmtree(self.home / "station-private"); self.assertEqual(self.finish(), 0, self.said)

    def test_a_differing_private_unit_or_drop_in_stays_unresolved(self):
        for name in ("s.service", "x.service.d/10-a.conf"):
            with self.subTest(name):
                shutil.rmtree(self.home / ".local", ignore_errors=True); self.differing(name)
                for _ in range(2): self.assertUnresolved(); self.assertIn(f"{name}: CONFLICT, left alone", self.said)
                for step in (lambda: shutil.rmtree(self.home / "station-private"), (self.home / "station-private").mkdir):
                    step(); self.assertUnresolved(); self.assertIn("UNRESOLVED, found by an earlier run", self.said)

    def test_it_is_resolved_by_installing_the_archives(self):
        self.differing(); self.assertUnresolved(); shutil.rmtree(self.home / "station-private"); self.mine.rename(self.tmp / "aside"); self.assertEqual(self.finish(), 4, self.said)
        self.unpack(); self.assertEqual(self.finish(), 0, self.said); self.assertPrivate(True); self.assertEqual(json.loads(self.record.read_text())["accepted"], [])
        shutil.rmtree(self.home / "station-private"); self.assertEqual(self.finish(), 0, self.said); self.assertPrivate(True)

    def test_it_is_resolved_by_accepting_this_machines(self):
        self.differing("x.service.d/10-a.conf"); self.assertUnresolved(); self.assertEqual(self.finish(keep=["other.service"]), 4, self.said); self.assertIn("not among the decrypted units", self.said); self.assertFalse(self.record.exists())
        self.assertEqual(self.finish(keep=[self.name]), 0, self.said); self.assertMine(); note = json.loads(self.record.read_text()); self.assertEqual(note["accepted"], [self.name]); self.assertNotIn(str(self.mine), note["targets"])
        self.assertEqual(self.finish(), 0, self.said); shutil.rmtree(self.home / "station-private")                   # remembered, with the folder and without
        for keep in ([], [self.name]): self.assertEqual(self.finish(keep=keep), 0, self.said); self.assertIn(f"this machine's own were accepted: {self.name}", self.said); self.assertMine()
        self.archive(private=True); self.assertEqual(self.finish(), 6, self.said)                  # accepted for that archive only

    def test_an_acceptance_needs_the_decrypted_part_and_a_name(self):
        self.differing(); shutil.rmtree(self.home / "station-private"); self.assertEqual(self.finish(keep=[self.name]), 4, self.said); self.assertFalse(self.record.exists()); self.assertMine()
        for args in (["--keep-unit"], ["--keep-unit", ""], ["--other", "x"]):
            done = subprocess.run(["bash", str(REPO / "deploy/finish_recovery.sh"), str(self.backup), *args], env=self.env, capture_output=True, text=True); self.assertEqual(done.returncode, 2); self.assertIn("Usage", done.stderr)

    def test_files_that_were_there_already_may_change_later(self):
        self.archive(); self.assertEqual(self.finish(), 0, self.said); self.history.write_text('{"last_episode": 8}'); self.assertEqual(self.finish(), 0, self.said); self.assertEqual(self.history.read_text(), '{"last_episode": 8}')

    def test_a_private_crontab_is_left_to_the_operator(self):
        table = self.write(self.tmp / "table", f"5 4 * * * TOKEN={MARK} /usr/bin/true\n"); cron = self.tmp / "bin/crontab"; none = cron.read_text(); cron.write_text(f"#!/bin/sh\ncat {table}\n")
        self.archive(private=True); cron.write_text(none); self.unpack(); self.assertEqual(self.finish(), 0, self.said); self.assertIn("TO DO: look at crontab.txt", self.said); self.assertNotIn(MARK, self.said)
        shutil.rmtree(self.home / "station-private"); self.assertEqual(self.finish(), 0, self.said); self.assertIn("TO DO: look at crontab.txt", self.said)
        cron.write_text(f"#!/bin/sh\ncat {table}\n"); self.assertEqual(self.finish(), 0, self.said); self.assertNotIn("TO DO: look at crontab.txt", self.said)

    def test_an_archive_that_contradicts_itself_about_its_private_part(self):
        self.private_archive(); a = self.tmp / "a"; pack = lambda: self.backup.unlink() or tarfile.open(self.backup, "w:gz")
        (a / "recovery-credentials/station_private.cred.age").unlink()
        with pack() as t: t.add(a, ".")
        self.assertEqual(self.finish(), 4, self.said); self.assertIn("contradicts itself", self.said)
        self.archive(); self.write(a / "recovery-credentials/station_private.cred.age")
        with pack() as t: t.add(a, ".")
        self.assertEqual(self.finish(), 4, self.said); self.assertIn("contradicts itself", self.said)

    def test_a_published_archive_from_before_3_5_0_needs_no_private_part(self):
        self.private_archive(); tar = self.tar; self.archive(histories=False); self.assertEqual(self.finish(), 0, self.said); self.assertIn("older than script version 3.5.0", self.said); self.assertNotIn("decrypt recovery", self.said)
        self.unpack(tar); self.assertEqual(self.finish(), 0, self.said); self.assertIn("is not of this archive; it was not used", self.said); self.assertPrivate(False)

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
        for code, status, words in ((0, 0, "recovery PASS"), (4, 4, "recovery INCOMPLETE"), (1, 4, "recovery INCOMPLETE"), (137, 4, "recovery INCOMPLETE"), (5, 0, "WITHOUT a recovery payload"), (6, 6, "PRIVATE PART PENDING")):
            self.write(self.tmp / "tools/finish_recovery.sh", f"#!/bin/sh\nexit {code}\n").chmod(0o755)
            done = subprocess.run(["bash", "-c", f"set -euo pipefail\n{fail}\nTOOLS={self.tmp}/tools ARCHIVE=x\n{end}"], capture_output=True, text=True); said = done.stdout + done.stderr
            self.assertEqual(done.returncode, status, said); self.assertIn(words, said); self.assertEqual("PASS" in said, code == 0)
            done = subprocess.run(["bash", "-c", f"set -euo pipefail\n{fail}\nTOOLS={self.tmp}/tools ARCHIVE=x APP_PROBLEM='x is not on main'\n{end}"], capture_output=True, text=True); said = done.stdout + done.stderr
            self.assertEqual(done.returncode, 4, said); self.assertIn("cannot install updates: x is not on main", said); self.assertNotIn("PASS", said)


class CompanionCheckoutTests(Base):
    def setUp(self):
        super().setUp(); script = (REPO / "deploy/recover_from_backup.sh").read_text(); cut = lambda name: script[script.index(f"{name}() {{"):script.index("\n}\n", script.index(f"{name}() {{")) + 3]
        self.functions = "set -euo pipefail\n" + cut("fail") + cut("intended_commit") + cut("seat_on_main") + cut("seed_checkout") + cut("adopt_remote") + cut("off_main"); self.script = script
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

    def behind(self):
        """An archive made on a commit that main has left behind."""
        git(self.source, "commit", "-q", "--allow-empty", "-m", "later"); self.tip = git(self.source, "rev-parse", "HEAD"); git(self.source, "checkout", "-q", "--detach", self.commit)
        git(self.source, "bundle", "create", "-q", str(self.kit / "x.bundle"), "HEAD", "main")

    def bash(self, text):
        return subprocess.run(["bash", "-c", f'{self.functions}t="$1" c="$2"\n{text}', "_", str(self.target), self.commit], capture_output=True, text=True)

    def adopt(self):
        """As the script does: detached during the stages, then given back its branch, then looked at."""
        done = self.bash('git -C "$t" checkout -q --detach "$c"; adopt_remote "$t" https://example.invalid/x.git; if p="$(off_main "$t" "$c")"; then echo "PROBLEM $p"; fi')
        self.assertEqual(done.returncode, 0, done.stderr); return done.stdout

    def test_a_commit_behind_main_ends_on_main_at_that_commit(self):
        self.behind(); branch = lambda: git(self.target, "symbolic-ref", "--short", "HEAD")
        for _ in range(2):                                                          # and again, as a resumed run does
            done = self.seed(); self.assertEqual(done.returncode, 0, done.stderr); self.assertEqual(self.adopt(), "")
            self.assertEqual((branch(), git(self.target, "rev-parse", "HEAD"), git(self.target, "rev-parse", "origin/main")), ("main", self.commit, self.tip))
            self.assertEqual(git(self.target, "rev-parse", "--abbrev-ref", "main@{upstream}"), "origin/main")
        git(self.target, "merge", "-q", "--ff-only", "origin/main"); self.assertEqual(git(self.target, "rev-parse", "HEAD"), self.tip)      # an update

    def test_a_bundle_without_main(self):
        git(self.source, "checkout", "-q", "--detach"); git(self.source, "bundle", "create", "-q", str(self.kit / "x.bundle"), "HEAD")
        done = self.seed(); self.assertEqual(done.returncode, 0, done.stderr); self.assertEqual(self.adopt(), ""); self.assertEqual(git(self.target, "symbolic-ref", "--short", "HEAD"), "main")

    def test_a_main_of_the_operator_is_never_moved(self):
        self.behind(); git(self.tmp, "clone", "-q", str(self.kit / "x.bundle"), str(self.target)); git(self.target, "checkout", "-q", "-b", "main", self.tip)
        for own in (False, True):
            if own: git(self.target, "checkout", "-q", "main"); git(self.target, "commit", "-q", "--allow-empty", "-m", "own")
            git(self.target, "branch", "-f", "work", "main"); before = git(self.target, "rev-parse", "main"); said = self.adopt()
            self.assertIn("It was not moved", said); self.assertIn("PROBLEM", said); self.assertIn("not on main", said)
            self.assertEqual((git(self.target, "rev-parse", "main"), git(self.target, "rev-parse", "work")), (before, before))
        git(self.target, "checkout", "-q", "work"); self.assertIn("is on branch work, not on main", self.bash('off_main "$t" "$c"').stdout)
        git(self.target, "checkout", "-q", "main"); self.assertIn("the archive's release is", self.bash('off_main "$t" "$c"').stdout)

    def test_an_unpublished_commit_stays_detached_and_is_said(self):
        git(self.source, "checkout", "-q", "--detach"); git(self.source, "commit", "-q", "--allow-empty", "-m", "unpublished"); self.commit = git(self.source, "rev-parse", "HEAD"); self.say(self.commit)
        git(self.source, "bundle", "create", "-q", str(self.kit / "x.bundle"), "HEAD", "main"); self.assertEqual(self.seed().returncode, 0); self.assertIn("PROBLEM", self.adopt())

    def test_an_application_whose_main_is_elsewhere_ends_the_restore_before_anything(self):
        self.behind(); script = self.script; i = script.index("if [ -d /opt/isadoraair/.git ] && PRESENT"); j = script.index("\nfi\n", i) + 4
        self.assertLess(i, script.index("for name in syndicated-ingest ogremote-ingest; do")); check = script[i:j].replace("/opt/isadoraair", str(self.target))
        run = lambda: self.bash(f'EXPECTED_APP_SHA="$c"\n{check}echo goes on')
        self.assertIn("goes on", run().stdout); self.assertEqual(self.seed().returncode, 0); self.assertIn("goes on", run().stdout)
        git(self.target, "merge", "-q", "--ff-only", "origin/main"); done = run(); self.assertEqual(done.returncode, 1); self.assertIn("It was not touched", done.stderr)
        self.assertEqual(git(self.target, "rev-parse", "main"), self.tip)
