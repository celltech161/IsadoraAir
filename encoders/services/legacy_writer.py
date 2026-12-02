"""Proof that the encoder service, and so any retired Legacy Aircheck writer, has stopped (2.1-A).

The r0152 Liquidsoap child writes ``/run/isadoraair/aircheck-current.audio`` with
no size or duration limit of its own; only the removed ``maintain_aircheck_buffer``
timer kept it bounded.  The supported transition therefore stops
``isadoraair-encoders`` before the retirement release is installed
(docs/LEGACY_AIRCHECK_RETIREMENT.md).  This module answers one question for that
step: has the service, with every process it started, terminated, and is nothing
about to start it again?

Authority is systemd, not a file scan.  Every process the encoder manager
starts, Liquidsoap included, inherits the service's control group and cannot
leave it without privileges the service does not have (no ``Delegate=``).  So:

* the unit is loaded, ``inactive``/``failed``, with no main or control process
  and no queued job;
* its unit file is ``disabled`` for the transition, so a reboot does not start
  it on a half-advanced checkout (the updater's explicit restart still works);
* its cgroup is gone or reports ``populated 0`` (which covers every
  descendant cgroup);
* as an independent supplement, nothing listens on the legacy telnet port
  ``127.0.0.1:1234``, which every legacy-bearing script opened alongside the
  writer.  This also catches a legacy Liquidsoap started outside the service.

Every check reads complete, world-readable state (``systemctl show``,
``cgroup.events``, ``/proc/net/tcp{,6}``), so the answer does not depend on the
caller's UID.  Any failure to read or parse one of them gives ``INDETERMINATE``,
never ``STOPPED``.  Nothing here writes, signals or opens anything for writing,
and no process command line or file content is read.
"""
import re
import subprocess
from pathlib import Path

ENCODER_UNIT = "isadoraair-encoders.service"
DEFAULT_CGROUP = "/system.slice/isadoraair-encoders.service"
LEGACY_TELNET_PORT = 1234

STOPPED = "stopped"
NOT_STOPPED = "not_stopped"
INDETERMINATE = "indeterminate"

_SHOW_PROPERTIES = ("LoadState", "ActiveState", "SubState", "MainPID", "ControlPID",
                    "Job", "ControlGroup", "UnitFileState")
_TCP_LISTEN = "0A"
_TCP_STATE = re.compile(r"[0-9A-Fa-f]{2}")


def systemctl_show(unit=ENCODER_UNIT, timeout=15):
    """``systemctl show`` properties of ``unit`` as a dict; raises on any failure."""
    args = ["systemctl", "show", unit] + [f"--property={name}" for name in _SHOW_PROPERTIES]
    result = subprocess.run(args, capture_output=True, timeout=timeout, check=False)
    if result.returncode != 0:
        raise OSError(f"systemctl show exited {result.returncode}")
    values = {}
    for line in result.stdout.decode("utf-8", "replace").splitlines():
        key, sep, value = line.partition("=")
        if sep:
            values[key] = value
    return values


def cgroup_populated(control_group, cgroup_root="/sys/fs/cgroup"):
    """True/False from ``cgroup.events``; False when the cgroup no longer exists.

    Raises OSError/ValueError when the answer cannot be established (no cgroup v2
    hierarchy at ``cgroup_root``, an unreadable or malformed events file).
    """
    root = Path(cgroup_root)
    if not (root / "cgroup.controllers").is_file():
        raise OSError(f"no cgroup v2 hierarchy at {cgroup_root}")
    events = root / control_group.lstrip("/") / "cgroup.events"
    try:
        text = events.read_text(encoding="ascii")
    except FileNotFoundError:
        if events.parent.exists():
            raise OSError(f"{events} is missing from an existing cgroup")
        return False
    for line in text.splitlines():
        key, _, value = line.partition(" ")
        if key == "populated" and value in ("0", "1"):
            return value == "1"
    raise ValueError(f"{events} has no populated line")


def tcp_listeners(port, tables=("/proc/net/tcp", "/proc/net/tcp6")):
    """Number of LISTEN sockets on ``port`` (any address); raises if a table cannot be read.

    Only a missing IPv6 table is tolerated (the kernel has no IPv6, so it can
    hold no IPv6 listener)."""
    count = 0
    for table in tables:
        try:
            lines = Path(table).read_text(encoding="ascii").splitlines()
        except FileNotFoundError:
            if table.endswith("6"):
                continue
            raise
        if not lines or "local_address" not in lines[0]:
            raise ValueError(f"{table} is not a TCP socket table")
        address_length = 32 if table.endswith("6") else 8
        endpoint = re.compile(rf"[0-9A-Fa-f]{{{address_length}}}:[0-9A-Fa-f]{{4}}")
        for line in lines[1:]:
            fields = line.split()
            if (len(fields) < 10 or not re.fullmatch(r"[0-9]+:", fields[0])
                    or not all(endpoint.fullmatch(field) for field in fields[1:3])
                    or not _TCP_STATE.fullmatch(fields[3]) or not 1 <= int(fields[3], 16) <= 0x0D
                    or not re.fullmatch(r"[0-9]+", fields[9])):
                raise ValueError(f"{table} has a malformed row")
            if fields[3].upper() == _TCP_LISTEN and int(fields[1].rsplit(":", 1)[1], 16) == port:
                count += 1
    return count


def encoder_service_stopped(show=systemctl_show, populated=cgroup_populated, listeners=tcp_listeners):
    """``(verdict, reasons)`` with verdict STOPPED, NOT_STOPPED or INDETERMINATE.

    STOPPED only when every check positively succeeded.  NOT_STOPPED when any
    check positively found a process, a queued job, a listener or boot
    enablement.  INDETERMINATE otherwise; reasons say why.
    """
    running, unknown = [], []
    try:
        props = show()
        missing = [name for name in _SHOW_PROPERTIES if name not in props]
        if missing:
            raise ValueError(f"systemctl show omitted {', '.join(missing)}")
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        props = None
        unknown.append(f"encoder unit state unavailable ({exc})")
    if props is not None:
        if props["LoadState"] != "loaded":
            unknown.append(f"{ENCODER_UNIT} is not loaded (LoadState={props['LoadState']!r})")
        if props["ActiveState"] not in ("inactive", "failed"):
            running.append(f"{ENCODER_UNIT} is {props['ActiveState']}/{props['SubState']}")
        for name in ("MainPID", "ControlPID"):
            if props[name] != "0":
                running.append(f"{ENCODER_UNIT} has {name}={props[name]}")
        if props["Job"]:
            running.append(f"{ENCODER_UNIT} has a queued job ({props['Job']})")
        if props["UnitFileState"] != "disabled":
            running.append(f"{ENCODER_UNIT} would start at boot (UnitFileState={props['UnitFileState']!r}); "
                           "disable it for the transition")
    for group in sorted({DEFAULT_CGROUP, (props or {}).get("ControlGroup") or DEFAULT_CGROUP}):
        try:
            if populated(group):
                running.append(f"cgroup {group} still has processes")
        except (OSError, ValueError) as exc:
            unknown.append(f"cgroup {group} could not be inspected ({exc})")
    try:
        found = listeners(LEGACY_TELNET_PORT)
        if found:
            running.append(f"{found} socket(s) listen on the legacy telnet port {LEGACY_TELNET_PORT}")
    except (OSError, ValueError) as exc:
        unknown.append(f"listening sockets could not be inspected ({exc})")
    if running:
        return NOT_STOPPED, running + unknown
    if unknown:
        return INDETERMINATE, unknown
    return STOPPED, []
