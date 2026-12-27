"""PROTOTYPE, not product code: holding the background analyzer quiet during an update.

Order matters and is the whole design: (1) the state found is durable, (2) the hold exists, (3) the watcher and timer
stop, (4) the analyzer is seen idle. From (2) on systemd starts none of the three units, also after a reboot. The
analyzer itself is never stopped. The record belongs to the station, not to one job: a later job inherits it, so the
state found before the FIRST hold is what comes back."""
from __future__ import annotations

import json
import os
from pathlib import Path

SERVICE, WATCHER, TIMER = "service", "path", "timer"
IDLE = {"inactive", "failed"}


class Busy(Exception):
    """The analyzer did not become idle in time. Nothing of the update was applied."""


class Cancelled(Exception):
    pass


def safe_to_resume(facts: dict) -> bool:
    """Only when the installed code and the database are known to belong together."""
    if facts.get("schema_matches_head") is not True:
        return False                                     # unknown counts as no
    if facts["head"] == facts["target"]:
        return True
    return facts["head"] == facts["installed"] and not facts["migration_started"]


class Lifecycle:
    def __init__(self, record: Path, hold: Path, systemd, worker_lock_held, clock, sleep):
        self.record_path, self.hold, self.systemd = Path(record), Path(hold), systemd
        self.worker_lock_held, self.clock, self.sleep = worker_lock_held, clock, sleep

    def _write(self, path: Path, text: str) -> None:
        temporary = path.with_name(path.name + ".new")
        with open(temporary, "w") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        folder = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(folder)
        finally:
            os.close(folder)

    def record(self) -> dict | None:
        try:
            return json.loads(self.record_path.read_text())
        except FileNotFoundError:
            return None

    def _save(self, record: dict, phase: str, **more) -> dict:
        record = {**record, "phase": phase, **more}
        self._write(self.record_path, json.dumps(record, sort_keys=True))
        return record

    def quiesce(self, job: str, *, wait_seconds: float, cancelled=lambda: False, progress=lambda text, seconds: None) -> None:
        record = self.record()
        if record is None or record["phase"] == "resumed":
            record = {"schema_version": 1, "found": {u: self.systemd.show(u) for u in (WATCHER, TIMER)}}
        record = self._save(record, "holding", job=job)
        self._write(self.hold, job + "\n")
        for unit in (WATCHER, TIMER):
            if self.systemd.show(unit)["ActiveState"] not in IDLE:
                self.systemd.stop(unit)
        began = self.clock()
        while True:
            state = self.systemd.show(SERVICE)["ActiveState"]
            if state in IDLE and not self.worker_lock_held():
                self._save(record, "quiet")
                return
            waited = self.clock() - began
            progress("a Track analysis is finishing" if state not in IDLE else "an analyzer started by hand is finishing", waited)
            if cancelled():
                raise Cancelled
            if waited >= wait_seconds:
                raise Busy(f"the analyzer was still at work after {int(waited)} seconds")
            self.sleep(2)

    def settle(self, facts: dict) -> str:
        """After success, failure, cancellation, or when the updater starts and finds a record. Repeatable."""
        record = self.record()
        if record is None or record["phase"] == "resumed":
            return "nothing_held"
        if not safe_to_resume(facts):
            self._save(record, "held")
            return "held"
        record = self._save(record, "resuming")
        self.hold.unlink(missing_ok=True)
        for unit in (WATCHER, TIMER):
            now, found = self.systemd.show(unit), record["found"][unit]
            if found["ActiveState"] != "active" or now["LoadState"] != "loaded":
                continue                                 # it was not running before, or is not installed
            if found["UnitFileState"] != now["UnitFileState"] and now["UnitFileState"] in ("disabled", "masked"):
                continue                                 # switched off by the operator meanwhile
            if now["ActiveState"] != "active":
                self.systemd.start(unit)
            if self.systemd.show(unit)["ActiveState"] != "active":
                self._save(record, "attention")
                return "attention"
        self._save(record, "resumed")
        return "resumed"
