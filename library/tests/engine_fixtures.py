"""A playout engine that says what it has loaded, for tests of anything that deletes a Track."""
import json
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

from webrequests import services as engine_status


def fresh_engine(testcase, **state):
    """Give ``testcase`` a current engine state. Returns a function that rewrites it."""
    folder = tempfile.TemporaryDirectory()
    testcase.addCleanup(folder.cleanup)
    path = Path(folder.name) / "engine_state.json"

    def say(**changed):
        path.write_text(json.dumps({"timestamp": time.time(), "decks": {"A": None, "B": None}, "queue": [],
                                    "log_id": None, **changed}))
    say(**state)
    testcase.enterContext(patch.object(engine_status, "ENGINE_STATE_PATH", path))
    return say
