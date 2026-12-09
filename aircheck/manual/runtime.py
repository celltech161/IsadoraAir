"""Private same-account engineering control socket and worker supervision."""
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import signal
import socket
import struct
import socketserver
import stat
import sys
import threading
import time

from django.core.signing import BadSignature

from aircheck.manual import capture, protocol
from aircheck.manual.recorder import WORKER_STALL

SOCKET_NAME = protocol.SOCKET_NAME


class ManualServiceError(RuntimeError):
    pass


@contextmanager
def lease(directory):
    directory = Path(directory)
    info = directory.lstat()
    if not directory.is_absolute() or not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() \
            or info.st_mode & 0o077:
        raise ManualServiceError("manual runtime directory must be private and owned by the station account")
    fd = os.open(directory / "manual-aircheck.lock",
                 os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ManualServiceError("manual service lease is not a regular file")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        path = directory / SOCKET_NAME
        if path.exists() or path.is_symlink():
            prior = path.lstat()
            if not stat.S_ISSOCK(prior.st_mode) or prior.st_uid != os.geteuid():
                raise ManualServiceError("manual control path is occupied")
            path.unlink()
        yield path
    finally:
        os.close(fd)


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        self.connection.settimeout(0.5)
        try:
            _, uid, _ = struct.unpack("3i", self.connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED,
                                                                      struct.calcsize("3i")))
            if uid != os.geteuid():
                raise ValueError("manual recorder requires the station account")
            line = self.rfile.readline(protocol.MAX_REQUEST + 1)
            if len(line) > protocol.MAX_REQUEST or not line.endswith(b"\n"):
                raise ValueError("manual request must be one bounded JSON line")
            request = json.loads(line)
            if request == {"action": "status"}:
                answer = self.server.recorder.durable_status()
            else:
                command = protocol.authenticate(request)
                if command["action"] == "start" and self.server.reconcile:
                    self.server.reconcile(self.server.recorder)
                answer = self.server.recorder.command(command["command_id"], command["action"],
                                                       command["recording_id"], actor=command["actor"],
                                                       placement=command.get("placement"),
                                                       scope=command.get("scope"))
        except (ValueError, BadSignature) as exc:
            answer = {"accepted": False, "reason": str(exc)}
        except OSError:
            return
        try:
            self.wfile.write(json.dumps(answer, sort_keys=True).encode() + b"\n")
        except OSError:
            pass


class Control(socketserver.UnixStreamServer):
    timeout = 0.2

    def __init__(self, path, recorder, reconcile=None):
        self.recorder = recorder
        self.reconcile = reconcile
        super().__init__(str(path), Handler, bind_and_activate=False)
        try:
            self.server_bind()
            os.chmod(path, 0o600)
            self.server_activate()
        except BaseException:
            self.server_close()
            raise

    def loop(self, stop):
        next_check = 0.0
        while not stop.is_set():
            self.progress = time.monotonic()
            if self.progress >= next_check:
                if self.reconcile:
                    self.reconcile(self.recorder)
                self.recorder.check_storage()
                self.recorder.try_continuation()
                next_check = self.progress + 1
            self.handle_request()


def run(recorder, station_source, runtime_dir, maintenance=None, reconcile=None, coordinator=None):
    stopped = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stopped.set())
    signal.signal(signal.SIGINT, lambda *_: stopped.set())
    recorder.capture = capture.CaptureThread(station_source, recorder, recorder.capture_event,
                                             admit=recorder.admit_capture, terminal=recorder.end_capture,
                                             name="manual-capture")
    with lease(runtime_dir) as path:
        try:
            with Control(path, recorder, reconcile) as control:
                recorder.capture.start()
                control.progress = time.monotonic()
                worker = threading.Thread(target=control.loop, args=(stopped,), daemon=True, name="manual-control")
                worker.start()
                if coordinator is not None:
                    # Release B: fault-isolated. Its failures are caught and reported in
                    # its own loop; it is not supervised as a recorder worker, so it can
                    # never stop capture, manual commands or finalization.
                    scheduler = coordinator(path)
                    recorder.coordinator = scheduler
                    recorder.continuation_gate = scheduler.continuation_gate
                    scheduler.capture_progress = recorder.carried_capture_progress
                    threading.Thread(target=scheduler.loop, args=(stopped,), daemon=True,
                                     name="manual-scheduler").start()
                background = None
                if maintenance is not None:
                    background = threading.Thread(target=maintenance.loop, args=(stopped,), daemon=True,
                                                  name="manual-finalizer")
                    background.start()
                problem = None
                try:
                    while not stopped.wait(0.1):
                        problem = recorder.worker_fault()
                        if not worker.is_alive() or time.monotonic() - control.progress > WORKER_STALL:
                            problem = problem or "manual command or storage control worker stopped or stalled"
                        if problem:
                            break
                finally:
                    stopped.set()
                    report = recorder.shutdown(problem)
                    print(json.dumps(report, sort_keys=True), file=sys.stderr, flush=True)
                active = recorder.active
                if problem or report["capture_thread_alive"] or report["pcm_close_result"] == "failed":
                    raise ManualServiceError(problem or "manual capture closure was not verified")
                if active:
                    active.thread.join(encoder_shutdown_limit())
                    if active.thread.is_alive():
                        active.kill_child()
                        raise ManualServiceError("manual encoder did not stop in time")
                worker.join(0.8)
                if worker.is_alive():
                    raise ManualServiceError("manual command worker did not stop in time")
                if background:
                    recorder.finish_orderly_shutdown()
                    background.join(0.8)
                    if background.is_alive():
                        raise ManualServiceError("manual finalization will resume from its durable disposition")
        finally:
            path.unlink(missing_ok=True)


def encoder_shutdown_limit():
    from aircheck.manual.encoder import DRAIN_TIMEOUT, TRANSPORT_TIMEOUT

    return DRAIN_TIMEOUT + TRANSPORT_TIMEOUT + 1
