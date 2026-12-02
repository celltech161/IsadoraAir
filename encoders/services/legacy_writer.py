"""Read-only detection of a still-running retired Legacy Aircheck writer (2.1-A).

The r0152 Liquidsoap child holds ``/run/isadoraair/aircheck-current.audio`` open
and has NO size or duration limit of its own: the 64 MiB ceiling was enforced
only by ``maintain_aircheck_buffer`` (timer) sending ``aircheck.reopen`` over the
telnet server.  This release removes that command, so an old writer left running
across the install would grow without bound.  The supported transition therefore
stops ``isadoraair-encoders`` before the install; this module lets the operator
prove the writer is gone (docs/LEGACY_AIRCHECK_RETIREMENT.md, section 6).

Nothing here writes, signals, opens or truncates anything; it only reads
``/proc/<pid>/fd`` link targets and ``stat`` sizes.  Only processes owned by the
calling user can be inspected, which is sufficient: the encoder service (and so
its Liquidsoap child) runs as the application user, and the command is run as
that user.  Process command lines and file contents are never read or printed.
"""
import os
import time

LEGACY_WORKING_PATH = "/run/isadoraair/aircheck-current.audio"


def find_open_handles(path=LEGACY_WORKING_PATH, proc_root="/proc", uid=None):
    """PIDs (owned by ``uid``, default the caller) holding ``path`` open, including a deleted-but-open inode."""
    uid = os.getuid() if uid is None else uid
    holders = []
    try:
        entries = os.listdir(proc_root)
    except OSError:
        return holders
    for name in entries:
        if not name.isdigit():
            continue
        fd_dir = os.path.join(proc_root, name, "fd")
        try:
            if os.stat(os.path.join(proc_root, name)).st_uid != uid:
                continue
            fds = os.listdir(fd_dir)
        except OSError:
            continue  # exited meanwhile, or not ours
        for fd in fds:
            try:
                target = os.readlink(os.path.join(fd_dir, fd))
            except OSError:
                continue
            if target == path or target == f"{path} (deleted)":
                holders.append(int(name))
                break
    return sorted(holders)


def buffer_growth(path=LEGACY_WORKING_PATH, settle_seconds=2.0, sleep=time.sleep):
    """(first_size, second_size) of the working file ``settle_seconds`` apart; ``None`` when it does not exist."""
    def size():
        try:
            return os.stat(path).st_size
        except FileNotFoundError:
            return None
    first = size()
    if first is None:
        return None, None
    sleep(settle_seconds)
    return first, size()


def writer_problems(path=LEGACY_WORKING_PATH, proc_root="/proc", uid=None, settle_seconds=2.0, sleep=time.sleep):
    """Reasons a legacy writer may still be running; empty means none is."""
    problems = []
    holders = find_open_handles(path, proc_root, uid)
    if holders:
        problems.append(f"{len(holders)} process(es) hold the legacy working file open (pids {holders})")
    first, second = buffer_growth(path, settle_seconds, sleep)
    if first is not None and second is not None and second != first:
        problems.append(f"the legacy working file is changing ({first} -> {second} bytes)")
    return problems
