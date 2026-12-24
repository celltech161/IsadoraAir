"""library.py SELECTION.json: compare the selected Tracks; prints one JSON row each, with Track IDs but no names or paths.

Source files are only read. A simulated mono copy lives in a temporary folder and is removed at once."""
import json, subprocess, sys, tempfile
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from compare import compare


def measure(row):
    base = {key: row[key] for key in ("id", "group", "kind", "thresholds")}
    try:
        with tempfile.TemporaryDirectory(prefix="mono-library-") as folder:
            path = row["path"]
            if row["group"].startswith("simulated"):
                path = Path(folder) / "mono.flac"
                subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-i", row["path"], "-map", "0:a:0", "-ac", "1", "-sample_fmt", "s16",
                                "-map_metadata", "-1", str(path)], check=True)
            return base | compare(path, tuple(row["thresholds"]))
    except Exception as exc:
        return base | {"error": f"{type(exc).__name__}: {str(exc)[:120]}".replace(row["path"], "<file>")}


if __name__ == "__main__":
    with ProcessPoolExecutor(3) as pool:
        for row in pool.map(measure, json.loads(Path(sys.argv[1]).read_text())):
            print(json.dumps(row), flush=True)
