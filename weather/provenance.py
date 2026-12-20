"""Generated-Weather-asset provenance -- P1 2.4 Pass G.

One small sidecar JSON file per generated artifact, written atomically
by weather/publication.py immediately after a successful publish.
Deliberately one sidecar PER artifact under WEATHER_DATA_DIR/provenance/
rather than one shared document multiple independent producer timers
(current_temp.py, wx_forecast.py x2 modes, wx_alert.py, amber_alert.py)
could race on writing.

Contains only operational facts -- never speech text or secrets:
schema version, category/artifact identity, canonical final path,
producer, generation timestamp (UTC), logical StationTTSVoice name,
the final artifact's own SHA-256, source kind, source timestamp/age,
and whether a fallback/cache was used. WxAlert additionally records
which alert family produced it (nws_watch_warning / ipaws_amber).

A missing sidecar (a legacy artifact published before this existed, or
before its producer's first post-r0057 regeneration) is NOT an error
-- weather.diagnostics reports that as `degraded`, not
`needs_attention`; see diagnostics.py's _apply_provenance_overlay().
An operator's Track Detail edit of the file's embedded tags is the one authorized
change to a published file (authorized_tag_edit below): when the file still matched
its record just before the edit, the record is brought up to date and the edit is
listed in ``metadata_edits``. A file that did not match is never accepted that way.
A provenance WRITE failure must be visible (the caller logs/notifies)
but must never undo an otherwise successfully published playable
asset -- see publication.py's best-effort call site for that
contract.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

SCHEMA_VERSION = 1
PROVENANCE_SUBDIR = "provenance"

_HASH_CHUNK_BYTES = 1024 * 1024


def provenance_path(data_dir: Path, category_code: str) -> Path:
    return Path(data_dir) / PROVENANCE_SUBDIR / f"{category_code}.json"


def sha256_of(path: Path) -> str:
    """Streams the file in fixed-size chunks rather than reading it
    whole -- Weather artifacts are short clips (well under a few MB),
    but there's no reason to hold the whole thing in memory just to
    hash it."""
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(_HASH_CHUNK_BYTES), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_provenance(
    data_dir,
    *,
    category_code: str,
    filename: str,
    final_path,
    producer: str,
    generated_at: str,
    voice: str = "",
    source_kind: str = "",
    source_age_seconds: float | None = None,
    used_fallback: bool = False,
    alert_family: str | None = None,
) -> Path:
    """Writes the sidecar atomically (temp file + os.replace, same
    directory as the final sidecar so the replace is same-filesystem).
    Computes the artifact's own SHA-256 at write time -- callers MUST
    call this only after `final_path` is the actual published file, so
    the recorded hash is truthful.

    Raises on failure (missing/unreadable final_path, directory not
    writable, etc.) -- callers must treat this as best-effort
    diagnostics: catch this, log/notify it, but never let it undo an
    otherwise-successful publish."""
    final_path = Path(final_path)
    path = provenance_path(data_dir, category_code)
    payload: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "category_code": category_code,
        "filename": filename,
        "final_path": str(final_path),
        "producer": producer,
        "generated_at": generated_at,
        "voice": voice,
        "sha256": sha256_of(final_path),
        "source_kind": source_kind,
        "source_age_seconds": source_age_seconds,
        "used_fallback": used_fallback,
        "alert_family": alert_family,
    }
    _write_payload(data_dir, category_code, payload)
    return path


def _write_payload(data_dir, category_code: str, payload: dict) -> None:
    """Replace the category's sidecar atomically (temp file in the same directory, then os.replace)."""
    path = provenance_path(data_dir, category_code)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.parent / f".{path.name}.{os.getpid()}.tmp"
    try:
        tmp_path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(tmp_path, path)
    finally:
        tmp_path.unlink(missing_ok=True)


#: How many authorized tag edits one record keeps; the oldest are dropped. A new publication starts a new record.
METADATA_EDIT_LIMIT = 20


def sidecar_for_file(data_dir, path):
    """``(category_code, payload)`` of the record whose final path is ``path``, or None (an ordinary file)."""
    try:
        target = os.path.realpath(path)
        records = sorted((Path(data_dir) / PROVENANCE_SUBDIR).glob("*.json"))
    except OSError:
        return None
    for record in records:
        try:
            payload = json.loads(record.read_text(encoding="utf-8"))
            recorded = payload.get("final_path") if isinstance(payload, dict) else None
            if recorded and os.path.realpath(recorded) == target:
                return record.stem, payload
        except (OSError, ValueError):
            continue
    return None


@contextlib.contextmanager
def authorized_tag_edit(data_dir, path, username: str = ""):
    """Around an operator's write of embedded tags into ``path`` (Track Detail, under the file's edit lock).

    Rewriting tags changes the file's bytes and so its SHA-256 although the audio is the same.  If the file is a
    published Weather recording whose record matched it just before the edit, and the edit completes, the record is
    updated to the edited file and the edit is added to ``metadata_edits`` (who, when, the hash it replaced);
    nothing else in the record changes.  Otherwise the record is left exactly as it is, so that

    * a file that was already replaced or damaged still disagrees with its record after the edit,
    * an edit that failed (however far it got) never updates the record, and
    * a file with no record is not even hashed.

    Updating the record is best effort: if it fails the edit stands and the record shows the file as changed."""
    found = sidecar_for_file(data_dir, path)
    before = None
    if found is not None:
        try:
            current = sha256_of(path)
        except OSError:
            current = None
        if current is not None and current == found[1].get("sha256"):
            before = current
    yield
    if before is None:
        return
    try:
        category_code = found[0]
        fresh, error = read_provenance(data_dir, category_code)
        if error or fresh.get("sha256") != before:
            return                                    # the record changed meanwhile: not ours to rewrite
        after = sha256_of(path)
        if after == before:
            return
        edits = list(fresh.get("metadata_edits") or [])
        edits.append({"at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                      "by": username, "previous_sha256": before})
        _write_payload(data_dir, category_code, {**fresh, "sha256": after,
                                                 "metadata_edits": edits[-METADATA_EDIT_LIMIT:]})
    except Exception:
        log.warning("The provenance record of %s could not be updated after a tag edit.", path, exc_info=True)


def read_provenance(data_dir, category_code: str):
    """Returns (payload_dict, error). error is None on success; a
    short string describing why reading failed otherwise ("missing" /
    "malformed JSON: ..."). Never raises -- diagnostics.py must stay
    side-effect-free and exception-free for ordinary missing/malformed
    data, exactly like its other _load_json_file() reads."""
    path = provenance_path(data_dir, category_code)
    if not path.is_file():
        return None, "missing"
    try:
        return json.loads(path.read_text(encoding="utf-8")), None
    except Exception as exc:
        return None, f"malformed JSON: {exc}"
