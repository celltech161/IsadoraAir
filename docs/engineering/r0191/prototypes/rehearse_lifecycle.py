"""The same lifecycle code against real systemd: the USER manager and uniquely named throwaway units only."""
import os, subprocess, sys, time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
from analyzer_lifecycle import Busy, Lifecycle
N = "r0191-lifecycle"; RUN = Path(os.environ["XDG_RUNTIME_DIR"]); U, W = RUN / "systemd/user", RUN / N
def sc(*a, check=True): return subprocess.run(["systemctl", "--user", *a], check=check, capture_output=True, text=True).stdout
class Real:
    def show(self, u): return dict(l.split("=", 1) for l in sc("show", f"{N}.{u}", "-p", "LoadState", "-p", "ActiveState", "-p", "UnitFileState").splitlines())
    def stop(self, u): assert u != "service"; sc("stop", f"{N}.{u}")
    def start(self, u): assert u != "service"; sc("start", f"{N}.{u}")
def clean():
    sc("stop", f"{N}.path", f"{N}.timer", f"{N}.service", check=False); subprocess.run(["rm", "-rf", str(W), *map(str, U.glob(N + ".*"))]); sc("daemon-reload"); sc("reset-failed", N + ".*", check=False)
def runs(): return (W / "runs").read_text().split() if (W / "runs").exists() else []
def say(ok, text): print("PASS" if ok else "FAIL", text); globals()["bad"] = globals().get("bad", 0) + (not ok)
clean(); W.mkdir(); U.mkdir(parents=True, exist_ok=True)
(U / f"{N}.service").write_text(f"[Unit]\nStartLimitIntervalSec=0\n[Service]\nType=oneshot\nExecStartPre=/bin/rm -f {W}/wake\nExecStart=/bin/sh -c 'echo start >> {W}/runs; sleep $$(cat {W}/length); echo end >> {W}/runs'\n")
(U / f"{N}.path").write_text(f"[Path]\nPathExists={W}/wake\n"); (U / f"{N}.timer").write_text("[Timer]\nOnActiveSec=1h\nOnUnitActiveSec=30min\n")
station = U / f"{N}.timer.d"; station.mkdir(); (station / "20-fallback.conf").write_text("[Timer]\nRandomizedDelaySec=1min\n")
for u in ("service", "path", "timer"): d = U / f"{N}.{u}.d"; d.mkdir(exist_ok=True); (d / "05-update-hold.conf").write_text(f"[Unit]\nConditionPathExists=!{W}/hold\n")
try:
    sc("daemon-reload"); real = Real(); life = lambda: Lifecycle(W / "record", W / "hold", real, lambda: False, time.monotonic, lambda s: time.sleep(0.2))
    ok = {"head": "b", "installed": "a", "target": "b", "migration_started": True, "schema_matches_head": True}
    (W / "length").write_text("2"); sc("start", f"{N}.path", f"{N}.timer"); (W / "wake").touch(); time.sleep(0.5)
    say(real.show("service")["ActiveState"] == "activating", "an analysis is running when the update asks")
    t = time.monotonic(); life().quiesce("j", wait_seconds=20); say(runs() == ["start", "end"] and time.monotonic() - t > 0.8, "the update waited; the analysis ended by itself")
    (W / "wake").touch(); sc("start", f"{N}.service"); sc("start", f"{N}.path", f"{N}.timer"); time.sleep(0.5)
    say(len(runs()) == 2, "wake, manual start, and starts of the watcher and timer: nothing runs during the hold")
    (W / "length").write_text("0"); say(life().settle({**ok, "schema_matches_head": None}) == "held" and (W / "hold").exists(), "unknown database state: still held")
    say(life().settle(ok) == "resumed", "resumed"); time.sleep(0.6)
    say(len(runs()) == 4 and real.show("path")["ActiveState"] == real.show("timer")["ActiveState"] == "active", "pending work ran once; watcher and timer active")
    say("20-fallback.conf" in sc("show", f"{N}.timer", "-p", "DropInPaths"), "the station's own timer drop-in is untouched")
    life().quiesce("k", wait_seconds=5); life().settle(ok); time.sleep(0.5); say(len(runs()) == 4, "nothing pending: nothing started")
    (W / "length").write_text("3"); (W / "wake").touch(); time.sleep(0.4)
    try: life().quiesce("l", wait_seconds=1); say(False, "should time out")
    except Busy: say(life().settle({**ok, "head": "a", "migration_started": False}) == "resumed" and real.show("service")["ActiveState"] == "activating", "timeout: the running analysis is left alone, units are back")
finally: clean()
sys.exit(bool(globals().get("bad")))
