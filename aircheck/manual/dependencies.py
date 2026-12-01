"""Encoder dependency verification that never occupies a watched thread.

A cold dependency check may legitimately take longer than the worker stall
limit. After startup, a needed check therefore runs on its own thread, bounded
by the probe time limits in :mod:`aircheck.manual.encoder`, with no recorder
lock held. A verified plan is reused while its executables are unchanged.
"""

import threading
import time

from aircheck.manual import encoder

# A warm check finishes inside this, so an ordinary change still applies at once.
# It stays far below the worker stall limit.
GRACE = 0.5
# An uncollected failure older than this is checked again.
FAILURE_TTL = 5

DISABLED = (None, "disabled")


class Check:
    def __init__(self, prepare, config):
        self.result = None
        self.finished = None
        self.done = threading.Event()
        self.thread = threading.Thread(target=self.run, args=(prepare, config),
                                       name="manual-dependency-check", daemon=True)

    def run(self, prepare, config):
        try:
            self.result = prepare(config), None
        except encoder.EncoderError as exc:
            self.result = None, str(exc)
        except Exception as exc:
            # A check that died must become an actionable failure, never a silent wait.
            self.result = None, f"encoder dependency check failed: {type(exc).__name__}: {exc}"
        finally:
            self.finished = time.monotonic()
            self.done.set()


class Verifier:
    """Verified plans per preset and rate. Its callers are already serialized:
    startup, and afterwards the single control thread."""

    def __init__(self, prepare):
        self.prepare = prepare
        self.verified = {}
        self.pending = {}

    @staticmethod
    def key(config):
        return config.preset, config.rate

    def cached(self, config):
        plan = self.verified.get(self.key(config))
        if plan is None:
            return None
        try:
            for executable in (plan.executable, plan.ffmpeg):
                if executable is not None:
                    executable.check(executable.path)
        except (OSError, encoder.EncoderError):
            del self.verified[self.key(config)]
            return None
        return plan

    def accept(self, config, result):
        if result[0] is not None:
            self.verified[self.key(config)] = result[0]
        return result

    def check_now(self, config):
        """Verify on the calling thread. Only for use before worker supervision starts."""
        if not config.enabled:
            return DISABLED
        plan = self.cached(config)
        if plan is not None:
            return plan, None
        try:
            return self.accept(config, (self.prepare(config), None))
        except encoder.EncoderError as exc:
            return None, str(exc)

    def resolve(self, config):
        """Return ``(plan, problem)``, or None while a check is still running."""
        if not config.enabled:
            return DISABLED
        plan = self.cached(config)
        if plan is not None:
            return plan, None
        key = self.key(config)
        check = self.pending.get(key)
        if check and check.done.is_set() and check.result[0] is None \
                and time.monotonic() - check.finished > FAILURE_TTL:
            check = None
        if check is None:
            check = Check(self.prepare, config)
            try:
                check.thread.start()
            except RuntimeError as exc:
                return None, f"encoder dependency check unavailable: {exc}"
            self.pending[key] = check
            check.done.wait(GRACE)
        if not check.done.is_set():
            return None
        del self.pending[key]
        return self.accept(config, check.result)
