"""Throwaway virtual environments; the reviewed jiter wheel and small wheels made here. No network.
test_controlled_wheel.py <reviewed jiter wheel>"""
import hashlib, shutil, subprocess, sys, tempfile, unittest, zipfile
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
from controlled_wheel import Incomplete, Refused, facts, install
JITER = Path(sys.argv.pop()); ROOT = Path(tempfile.mkdtemp(prefix="r0191-wheel-")); BASE = ROOT / "base"
subprocess.run([sys.executable, "-m", "venv", BASE], check=True)
def wheel(store, name, version, body="x = 1\n", needs=(), tag="py3-none-any", extra=None):
    f = store / f"{name}-{version}-{tag}.whl"; info = f"{name}-{version}.dist-info"
    with zipfile.ZipFile(f, "w") as z:
        z.writestr(f"{name}.py", body); z.writestr(f"{info}/METADATA", f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n" + "".join(f"Requires-Dist: {n}\n" for n in needs) + "\n")
        z.writestr(f"{info}/WHEEL", f"Wheel-Version: 1.0\nGenerator: t\nRoot-Is-Purelib: true\nTag: {tag}\n")
        for n, b in (extra or {}).items(): z.writestr(n, b)
        z.writestr(f"{info}/RECORD", "".join(f"{n},,\n" for n in z.namelist()) + f"{info}/RECORD,,\n")
    return f
def allow(f, replaces=None, **k): n, v = f.name.split("-")[:2]; return {"name": n, "version": v, "filename": f.name, "sha256": hashlib.sha256(f.read_bytes()).hexdigest(), "replaces": replaces, **k}
class Wheels(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(dir=ROOT)); self.store = self.dir / "store"; self.store.mkdir(); self.venv = self.dir / "venv"
        subprocess.run([sys.executable, "-m", "venv", "--without-pip", self.venv], check=True)
        site = next(self.venv.glob("lib/python3*/site-packages")); shutil.copytree(next(BASE.glob("lib/python3*/site-packages")), site, dirs_exist_ok=True); self.site = site
    def refused(self, items, text):
        before = facts(self.venv)["packages"]
        with self.assertRaisesRegex(Refused, text): install(self.venv, self.store, items)
        self.assertEqual(facts(self.venv)["packages"], before)
    def test_reviewed_jiter_then_again(self):
        f = Path(shutil.copy(JITER, self.store)); item = allow(f); self.assertEqual(install(self.venv, self.store, [item]), "installed"); self.assertEqual(install(self.venv, self.store, [item]), "already_installed")
        next(self.site.glob("jiter/__init__.py")).write_text("# other\n"); self.refused([item], "with other files")
    def test_altered_missing_foreign_or_source_artifact(self):
        f = Path(shutil.copy(JITER, self.store)); item = allow(f); f.write_bytes(f.read_bytes() + b"x"); self.refused([item], "not the authorized one"); f.unlink(); self.refused([item], "missing")
        self.refused([allow(wheel(self.store, "aa", "1", tag="cp39-cp39-win_amd64"))], "not for this interpreter")
        s = self.store / "aa-1.tar.gz"; s.write_bytes(b"x"); self.refused([allow(s, version="1")], "binary wheel"); self.refused([allow(wheel(self.store, "aa", "1"), version="2")], "another package or version")
    def test_dependency_closure_and_conflict(self):
        a = wheel(self.store, "aa", "1", needs=["bb>=2"]); self.refused([allow(a)], "outside the authorized set"); b1 = wheel(self.store, "bb", "1"); self.refused([allow(a), allow(b1)], "outside")
        self.assertEqual(install(self.venv, self.store, [allow(a), allow(wheel(self.store, "bb", "2"))]), "installed"); self.refused([allow(wheel(self.store, "bb", "3"))], "but the authorization replaces none")
        self.assertEqual(install(self.venv, self.store, [allow(wheel(self.store, "bb", "3"), replaces="2")]), "installed")
    def test_wheel_that_reaches_outside(self):
        for n in ("../evil.py", "evil.pth", "aa-1.data/scripts/tool"): self.refused([allow(wheel(self.store, "aa", "1", extra={n: "x"}))], "outside its packages")
    def test_damage_or_an_unrelated_change_during_installation_is_reported(self):
        a = allow(wheel(self.store, "aa", "1"))
        with self.assertRaises(Incomplete): install(self.venv, self.store, [a], before_verify=lambda: (self.site / "aa.py").write_text("cut"))
        c = allow(wheel(self.store, "cc", "1"))
        with self.assertRaises(Incomplete): install(self.venv, self.store, [c], before_verify=lambda: shutil.rmtree(self.site / "aa-1.dist-info"))
    def test_replacement_cut_short_leaves_neither_version(self):
        """Why an upgrade in place is not safe beside a running application."""
        install(self.venv, self.store, [allow(wheel(self.store, "aa", "1"))]); new = allow(wheel(self.store, "aa", "2"), replaces="1")
        def cut(): (self.site / "aa.py").unlink(); shutil.rmtree(self.site / "aa-2.dist-info")
        with self.assertRaises(Incomplete): install(self.venv, self.store, [new], before_verify=cut)
        self.assertNotIn("aa", {p[0] for p in facts(self.venv)["packages"]}); self.refused([new], "no version is installed")
try: unittest.main(verbosity=2, exit=False)
finally: shutil.rmtree(ROOT)
