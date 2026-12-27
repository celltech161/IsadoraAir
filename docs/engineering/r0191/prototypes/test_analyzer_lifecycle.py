"""The lifecycle against a small model of systemd, with a crash (and a reboot) after every single effect."""
import itertools, json, sys, tempfile, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
from analyzer_lifecycle import Busy, Cancelled, Lifecycle, safe_to_resume

class Crash(Exception): pass

class World:
    """Three units with the conditions measured in the rehearsal, a wake file, and one analyzer run of a given length."""
    def __init__(self, folder, path="active", timer="active", enabled="enabled", busy=0, lock=0, installed=True):
        self.dir = Path(folder); self.hold = self.dir / "hold"; self.now = 0.0; self.wake = False
        self.active = {"path": path, "timer": timer}; self.enabled = {"path": enabled, "timer": enabled}
        self.until, self.lock_until, self.installed = busy, lock, installed
        self.starts = []; self.budget = None; self.killed = False; self.effects = 0
    def effect(self):
        self.effects += 1
        if self.budget is not None:
            self.budget -= 1
            if self.budget < 0: raise Crash
    def running(self): return self.now < self.until
    def try_service(self):
        if self.hold.exists() or self.running(): return
        self.wake = False; self.starts.append(self.now); self.until = self.now + 1
    def poke(self):
        """A request arrives: the wake file, and the watcher if it is active."""
        self.wake = True
        if self.active["path"] == "active": self.try_service()
    def show(self, unit):
        if not self.installed: return {"LoadState": "not-found", "ActiveState": "inactive", "UnitFileState": ""}
        if unit == "service": return {"LoadState": "loaded", "ActiveState": "activating" if self.running() else "inactive", "UnitFileState": "static"}
        return {"LoadState": "loaded", "ActiveState": self.active[unit], "UnitFileState": self.enabled[unit]}
    def stop(self, unit):
        assert unit != "service", "the analyzer itself is never stopped"
        self.effect(); self.active[unit] = "inactive"
    def start(self, unit):
        assert unit != "service"; self.effect()
        if self.hold.exists(): return
        self.active[unit] = "active"
        if unit == "path" and self.wake: self.try_service()
    def reboot(self):
        self.until = self.lock_until = self.now
        for unit in ("path", "timer"): self.active[unit] = "active" if self.enabled[unit] == "enabled" and not self.hold.exists() else "inactive"
    def life(self):
        life = Lifecycle(self.dir / "record", self.hold, self, lambda: self.now < self.lock_until, lambda: self.now, self.sleep)
        write = life._write
        def counted(path, text): self.effect(); write(path, text)
        life._write = counted
        return life
    def sleep(self, s): self.now += s

GOOD = {"head": "a", "installed": "a", "target": "b", "migration_started": False, "schema_matches_head": True}
DONE = {**GOOD, "head": "b", "migration_started": True}
TORN = {**GOOD, "migration_started": True}

class Lifecycles(unittest.TestCase):
    def world(self, **k):
        folder = tempfile.TemporaryDirectory(); self.addCleanup(folder.cleanup); return World(folder.name, **k)
    def test_ordinary_update_restores_and_runs_pending_work_once(self):
        w = self.world(); w.life().quiesce("j", wait_seconds=10); w.poke(); self.assertEqual(w.starts, [])
        self.assertEqual(w.life().settle(DONE), "resumed"); self.assertEqual(len(w.starts), 1); self.assertEqual(w.active, {"path": "active", "timer": "active"})
    def test_nothing_pending_starts_nothing(self):
        w = self.world(); w.life().quiesce("j", wait_seconds=10); w.life().settle(DONE); self.assertEqual(w.starts, [])
    def test_waits_for_a_run_and_for_one_started_by_hand(self):
        for k in ({"busy": 500}, {"lock": 700}):
            w = self.world(**k); seen = []; w.life().quiesce("j", wait_seconds=4500, progress=lambda t, s: seen.append((t, s)))
            self.assertGreaterEqual(w.now, max(k.values())); self.assertTrue(seen)
    def test_timeout_and_cancel_change_nothing_and_restore(self):
        w = self.world(busy=9999)
        with self.assertRaises(Busy): w.life().quiesce("j", wait_seconds=100)
        self.assertEqual(w.life().settle(GOOD), "resumed"); self.assertTrue(w.running()); self.assertEqual(w.active["path"], "active")
        w = self.world(busy=9999)
        with self.assertRaises(Cancelled): w.life().quiesce("j", wait_seconds=100, cancelled=lambda: w.now > 10)
        self.assertEqual(w.life().settle(GOOD), "resumed"); self.assertFalse(w.hold.exists())
    def test_units_that_were_off_stay_off(self):
        w = self.world(path="active", timer="inactive"); w.enabled["timer"] = "disabled"; w.life().quiesce("j", wait_seconds=5); w.life().settle(DONE)
        self.assertEqual(w.active, {"path": "active", "timer": "inactive"})
        w = self.world(); w.life().quiesce("j", wait_seconds=5); w.enabled["timer"] = "disabled"; w.life().settle(DONE); self.assertEqual(w.active["timer"], "inactive")
    def test_station_without_an_analyzer(self):
        w = self.world(installed=False); w.life().quiesce("j", wait_seconds=5); self.assertEqual(w.life().settle(DONE), "resumed")
    def test_uncertain_state_stays_held_and_the_next_job_restores_the_first_state(self):
        w = self.world(); w.life().quiesce("one", wait_seconds=5); w.poke()
        for facts in (TORN, {**DONE, "schema_matches_head": None}, {**DONE, "head": "c"}): self.assertEqual(w.life().settle(facts), "held")
        w.reboot(); w.poke(); self.assertEqual(w.starts, []); self.assertEqual(w.active, {"path": "inactive", "timer": "inactive"})
        w.life().quiesce("two", wait_seconds=5); self.assertEqual(w.life().settle(DONE), "resumed")
        self.assertEqual(w.active, {"path": "active", "timer": "active"}); self.assertEqual(len(w.starts), 1)
    def test_a_crash_or_reboot_after_every_effect(self):
        """Whatever was cut short, no analyzer starts between 'quiet' and the decision, and the end is the state found."""
        cases = 0
        for busy, reboot, facts, stage in itertools.product((0, 7), (False, True), (GOOD, DONE, TORN), ("quiesce", "settle")):
            for n in range(40):
                w = self.world(busy=busy)
                if stage == "settle": w.life().quiesce("j", wait_seconds=60); w.poke()
                w.budget = n
                try: w.life().quiesce("j", wait_seconds=60) if stage == "quiesce" else w.life().settle(facts)
                except Crash: cut = True
                else: cut = False
                w.budget = None
                if reboot: w.reboot()
                w.poke(); cases += 1
                if stage == "quiesce":                   # the job resumes and quiesces again
                    w.life().quiesce("j", wait_seconds=60); before = len(w.starts); w.poke(); self.assertEqual(len(w.starts), before); self.assertFalse(w.running())
                end = w.life().settle(facts)
                if facts is TORN: self.assertEqual((end, w.active), ("held", {"path": "inactive", "timer": "inactive"}))
                else: self.assertIn(end, ("resumed", "nothing_held")); self.assertEqual(w.active, {"path": "active", "timer": "active"}); self.assertFalse(w.hold.exists())
                if not cut: break
        print("interruption cases:", cases, file=sys.stderr)
    def test_decision_table(self):
        self.assertTrue(safe_to_resume(GOOD)); self.assertTrue(safe_to_resume(DONE)); self.assertFalse(safe_to_resume(TORN)); self.assertFalse(safe_to_resume({**GOOD, "schema_matches_head": None}))
unittest.main(verbosity=2)
