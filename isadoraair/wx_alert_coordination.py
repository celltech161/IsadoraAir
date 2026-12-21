"""What became of each run of the alert coordinator (``weather_ingest/wx_alert.py``), for Weather Health.

The coordinator records its own errors in ``wx_alert_state.json``, but a run that never gets that far leaves nothing
there: it could not be launched, it exited without writing, or the poller stopped it at its timeout.  The poller that
started it is the one that sees this, so it records the outcome here, beside the status records it already keeps
(``nws_alert_fetch_status.json``, ``amber_fetch_status.json``).

One record per caller (``wx_alert_coordination_nws.json``, ``wx_alert_coordination_amber.json``), each written only by
its own poller and replaced atomically: no shared file, no read-modify-write between pollers.  Both pollers run the
same coordinator over both sources, so Weather Health judges the newest outcome of either.  A later success replaces
a failure (the record is overwritten, nothing obsolete is kept).  Evidence only: nothing that airs reads it.

Not imported by the audio engine.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

OK, EXIT, TIMEOUT, LAUNCH = "ok", "exit", "timeout", "launch"
CALLERS = ("nws", "amber")


def filename(caller):
    return f"wx_alert_coordination_{caller}.json"


def _stamp(moment):
    return moment.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else None


def build_record(previous, outcome, *, started, finished, exit_code=None, error=None):
    """The record of one run.  ``failing_since`` is the start of the unbroken run of failures it belongs to."""
    ok = outcome == OK
    failing_since = None
    if not ok:
        failing_since = previous.get("failing_since") if isinstance(previous, dict) and previous.get("ok") is False else None
        failing_since = failing_since or _stamp(finished)
    return {"ok": ok, "outcome": outcome, "exit_code": exit_code, "started_at": _stamp(started),
            "checked_at": _stamp(finished), "failing_since": failing_since, "error": error}


def _write(path, record):
    path = Path(path)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(record, fh, sort_keys=True)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


def run(script, timeout, data_dir, caller, log, *, clock=None):
    """Run the coordinator and wait for it, then record how it ended.  Never raises (a coordinator failure must not
    disturb its poller's own cycle) and never blocks on the record: failing to write it is logged."""
    clock = clock or (lambda: datetime.now(timezone.utc))
    path = Path(data_dir) / filename(caller)
    started = clock()
    outcome, exit_code, error = OK, 0, None
    try:
        result = subprocess.run([sys.executable, script], check=False, timeout=timeout)
        exit_code = result.returncode
        if exit_code != 0:
            outcome, error = EXIT, f"exited {exit_code}"
            log.error("Alert coordinator (wx_alert.py) exited %d; it retries next cycle.", exit_code)
    except subprocess.TimeoutExpired:
        outcome, exit_code, error = TIMEOUT, None, f"stopped after {timeout} s"
        log.error("Alert coordinator (wx_alert.py) timed out after %ss.", timeout)
    except Exception as exc:
        outcome, exit_code, error = LAUNCH, None, f"could not be run ({type(exc).__name__})"
        log.error("Failed to run the alert coordinator: %s", exc)
    try:
        try:
            previous = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            previous = None
        _write(path, build_record(previous, outcome, started=started, finished=clock(), exit_code=exit_code, error=error))
    except Exception as exc:
        log.warning("Could not record the alert coordinator's outcome: %s", exc)
    return outcome


def read_outcomes(data_dir):
    """``{caller: record}`` for the records that exist and are well formed (an unreadable one is simply absent)."""
    found = {}
    for caller in CALLERS:
        try:
            record = json.loads((Path(data_dir) / filename(caller)).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if (isinstance(record, dict) and isinstance(record.get("ok"), bool) and _parse(record.get("checked_at"))
                and record.get("outcome") in (OK, EXIT, TIMEOUT, LAUNCH)):
            found[caller] = record
    return found


def latest(outcomes, now):
    """The newest outcome of either caller as ``(caller, record)``, or None.  A record dated after ``now`` (a clock
    that moved back) is not trusted over a real one."""
    dated = [(_parse(r["checked_at"]), caller, r) for caller, r in outcomes.items()]
    sane = [item for item in dated if item[0] <= now] or dated
    if not sane:
        return None
    _when, caller, record = max(sane, key=lambda item: item[0])
    return caller, record


def failure(outcomes, now):
    """The failing run of coordinators that Weather Health must report, or None when the newest outcome is a success
    (or there is none): ``{"caller", "outcome", "error", "since", "checked_at"}``."""
    newest = latest(outcomes, now)
    if newest is None or newest[1]["ok"]:
        return None
    caller, record = newest
    return {"caller": caller, "outcome": record["outcome"], "error": record.get("error"),
            "since": record.get("failing_since") or record["checked_at"], "checked_at": record["checked_at"]}
