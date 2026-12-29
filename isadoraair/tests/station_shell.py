"""What the restore and backup scripts find on a station, for test modules that run them for real.

The test runner works with ``umask 077``. A station's shell has 022, and the scripts, the archives and the protected
slots are checked for the modes that follow from it. And ``systemd-analyze verify``, which stage 90 runs for information
only, writes below /run/systemd when it can; inside the test sandbox the isolation proof then rightly reports that
directory for every later child process. A module that calls ``enter()`` from ``setUpModule`` has both put right until
its end. Nothing of the sandbox itself is changed."""
import os
import shutil
import tempfile
import unittest
from pathlib import Path


def enter():
    unittest.addModuleCleanup(os.umask, os.umask(0o022))
    folder = Path(tempfile.mkdtemp(prefix="isadoraair-restore-shims-"))
    unittest.addModuleCleanup(shutil.rmtree, folder, True)
    shim = folder / "systemd-analyze"
    shim.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    shim.chmod(0o755)
    unittest.addModuleCleanup(os.environ.__setitem__, "PATH", os.environ["PATH"])
    os.environ["PATH"] = f"{folder}{os.pathsep}{os.environ['PATH']}"
