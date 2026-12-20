"""Combined Weather/AMBER spoken-alert state, shared by the producer and the engine.

The single announcement Track (``LIBRARY_ROOT/WxAlert/wx_alert.flac``) is rebuilt by ONE coordinator
(``weather_ingest/wx_alert.py``) from both source snapshots: NWS watches/warnings and AMBER-family alerts.
After each decision the coordinator writes a small state record next to the snapshots
(``WEATHER_DATA_DIR/wx_alert_state.json``).  The playback engine reads the same record, locally and without
network access, when it reconciles an ``insert_urgent`` WxAlert nudge and again at the final deck-open boundary.

This module is pure Python on purpose: ``weather_ingest`` runs in its own virtualenv without Django and imports
it the same way it imports ``isadoraair.engine_commands``.

The record is the authority for WHAT should air:

* ``generation`` -- a monotonic logical identity, bumped on every published content change and on deactivation.
  It is never a filename.
* ``items`` -- what the generation says, in spoken order: ``{"source", "key", "kind", "text"}``, ``kind`` "full"
  (an alert's description, read when new or materially changed) or "reminder" (its short reminder line).
  Playback is authorized only while every item is still exactly what the current source snapshots say for that
  alert (``items_current``): a cancellation, a material update, an expired message or an event past its end takes
  effect at once.
* ``active`` -- an announcement for this generation is current and may begin playback.
* ``valid_until`` -- the earliest authoritative source expiration of the included alerts.  Nothing begins
  playback at or after it, even when both pollers have stopped.
* ``published_at`` -- when this generation's audio became the published file.  A playback claim
  (``LogItem.playback_claimed_at``) at or after it proves the generation was handed to a deck: the engine opens
  the file only while this record names that file (see ``audio``) and while holding the publication lock
  shared, so an earlier generation's claim always precedes the later generation's ``published_at``.
* ``audio`` -- the published file's (size, mtime_ns). Used only to validate the file at deck open.
  Guarded publication reserves a new mtime before decoding and returns that identity from the commit.
  The staged inode keeps its identity when renamed. Abort recovery restores the last-good hard link
  with its original size and mtime. Both deck-open locks cover recovery as well as publication.

* ``fingerprint`` / ``sources`` -- the identity of ``items`` and the source states it was built from.  The check
  against the CURRENT source snapshots (``playback_decision`` with ``data_dir``) needs no lock shared between the
  pollers and the coordinator (snapshots are replaced atomically and read whole).  The two sources are
  independent: a missing or unreadable snapshot is unknown -- it adds nothing and withdraws nothing.  What was
  already published from it stays authorized until the record's ``valid_until``; the other source carries on.
* ``announced`` / ``delivered_at`` / ``last_delivered_at`` -- the coordinator's delivery record (iWeather): which
  alert contents have actually aired, from the engine's persisted playback claims and ``played_at`` (actual air
  start).  The engine derives delivery itself (which survives a restart); it reads ``announced`` only to refuse a
  generation while a current alert with new content is missing from it (``awaiting_announcement``).

Schema 2 (iWeather).  A schema 1 record (r0137-r0165) is never authority for playback; the coordinator replaces it
on its first pass (``read_state(..., accept_legacy=True)``).
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

SCHEMA_VERSION = 2
ROUTINE_REFRESH_STATUS_FILENAME = "routine_alert_refresh.json"
LEGACY_SCHEMA_VERSION = 1
AMBER_FETCH_STATUS_FILENAME = "amber_fetch_status.json"   # amber_poll.py's last attempt, for Weather Health
STATE_FILENAME = "wx_alert_state.json"
CATEGORY_CODE = "WxAlert"
AUDIO_FILENAME = "wx_alert.flac"


# Source snapshots (written atomically by the pollers) and their states.
SOURCE_FILES = {"nws": "active_watches_warnings.json", "amber": "active_amber_alerts.json"}
SOURCE_ORDER = ("nws", "amber")
OK, DISABLED, MISSING, LEGACY = "ok", "disabled", "missing", "legacy"   # plus "malformed: ..."
KNOWN_STATES = (OK, DISABLED)


def state_path(data_dir) -> Path:
    return Path(data_dir) / STATE_FILENAME


def audio_path(library_root) -> Path:
    """The one canonical announcement file (and Track filepath)."""
    return Path(library_root) / CATEGORY_CODE / AUDIO_FILENAME


def format_ts(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


def parse_ts(value):
    """An aware datetime, or None for missing/unparseable input (callers fail closed)."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def read_state(path, *, accept_legacy=False):
    """``(state_dict, None)`` or ``(None, "missing" | "legacy" | "malformed: ...")``.  Never raises for ordinary
    missing/corrupt data.  With ``accept_legacy`` a schema 1 record is returned as ``(state_dict, "legacy")``."""
    path = Path(path)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None, "missing"
    except OSError as exc:
        return None, f"unreadable: {exc}"
    try:
        data = json.loads(raw)
    except ValueError as exc:
        return None, f"malformed: {exc}"
    if isinstance(data, dict) and data.get("schema") == LEGACY_SCHEMA_VERSION:
        return (data, "legacy") if accept_legacy else (None, "legacy")
    if not isinstance(data, dict) or data.get("schema") != SCHEMA_VERSION:
        return None, "malformed: unexpected schema"
    return data, None


def write_state(path, state: dict) -> None:
    """Atomic replace (same-directory temp file + fsync + os.replace)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = dict(state, schema=SCHEMA_VERSION)
    tmp = path.parent / f".{path.name}.{os.getpid()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, sort_keys=True)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass


def audio_identity(path):
    """``{"size", "mtime_ns"}`` of the file at ``path`` now, or None when it does not exist."""
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return None
    return {"size": st.st_size, "mtime_ns": st.st_mtime_ns}


# ---------------- effective spoken content (coordinator AND engine) ----------------

def read_snapshot(path, source=None):
    """``(entries, status)``.  Only ``OK`` (a readable list -- possibly a confirmed-empty one) is authoritative.
    ``MISSING`` (no file: never produced, or lost) and ``"malformed: ..."`` are unknown, never "empty";
    ``LEGACY`` is an NWS snapshot written before r0137 (entries without identity/validity).  A list that holds
    something but no alert record at all is malformed."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return None, MISSING
    except (OSError, ValueError) as exc:
        return None, f"malformed: {exc}"
    if not isinstance(data, list):
        return None, "malformed: not a list"
    if data and not any(isinstance(e, dict) for e in data):
        return None, "malformed: no alert records"
    if source == "nws" and any(isinstance(e, dict) and "key" not in e for e in data):
        return None, LEGACY
    return data, OK


def _entry_deadline(source, entry):
    """The authoritative end of validity of an r0165-style entry, or None when the source gave none."""
    names = ("expires", "ends") if source == "nws" else ("expires",)
    candidates = [parse_ts(entry.get(name)) for name in names]
    candidates = [c for c in candidates if c is not None]
    return min(candidates) if candidates else None


def amber_forecast_until(entries, now):
    """When the first of those lines stops being true, or None with no line."""
    ends = [_entry_deadline("amber", e) for e in (entries if isinstance(entries, list) else ())
            if isinstance(e, dict) and str(e.get("text_core") or "").strip()]
    return min((end for end in ends if end is not None and end > now), default=None)


def amber_forecast_lines(entries, now):
    """What a forecast says of the AMBER-family alerts at ``now``: ``text_core`` of each still in effect, in feed
    order.  The announcement's rule applies: nothing past its expiry, nothing without one."""
    lines = []
    for entry in entries if isinstance(entries, list) else ():
        if not isinstance(entry, dict):
            continue
        until = _entry_deadline("amber", entry)
        core = str(entry.get("text_core") or "").strip()
        if core and until is not None and until > now:
            lines.append(core)
    return lines


def _validity(source, entry):
    """``(detail_until, valid_until)``: until when an entry's full description may be read, and until when the alert
    is in effect (its short reminder).  iWeather NWS records carry both (the 24-hour stale ceiling included, see
    weather_ingest/lib/nws_alerts.py); any other entry is valid for both until its authoritative end."""
    if source == "nws" and "detail_until" in entry and "valid_until" in entry:
        return parse_ts(entry.get("detail_until")), parse_ts(entry.get("valid_until"))
    deadline = _entry_deadline(source, entry)
    return deadline, deadline


def _material(source, entry, text):
    material = entry.get("material") if source == "nws" else None
    if isinstance(material, dict) and material:
        return material
    return {"text": hashlib.sha256(text.encode("utf-8")).hexdigest()} if text else {}


def _entry_key(source, entry):
    if source == "nws":
        return str(entry.get("key") or entry.get("event") or "")
    return str(entry.get("identifier") or entry.get("event") or "")


def unknown_sources(sources):
    """The sources of ``effective_alerts`` whose content cannot be established."""
    return {source for source, status in sources.items() if status not in KNOWN_STATES}


def effective_alerts(data_dir, now, *, disabled=()):
    """``(alerts, sources, excluded)`` from the snapshots in ``data_dir`` at ``now``.

    Each source stands alone.  A source listed in ``disabled`` is authoritatively empty whatever its snapshot
    holds.  Otherwise a source is known when its snapshot is readable; one that is not contributes nothing, and
    ``sources`` says why.  ``alerts`` is None only when no source is known.  Entries past their authoritative end,
    or with none, are excluded (listed in ``excluded``).

    Each alert: ``source``, ``key``, ``event``; ``text`` -- its full description while that is current, else "",
    with ``deadline`` (None without text); ``reminder`` -- its current short reminder line (NWS only; "" when its
    type has none), with ``until``, the end of the alert; ``material`` -- what decides whether it is new or
    materially changed (NWS: the poller's ``material``; AMBER and older entries: the text)."""
    sources, alerts, excluded = {}, [], []
    for source in SOURCE_ORDER:
        if source in disabled:
            sources[source] = DISABLED
            continue
        entries, status = read_snapshot(Path(data_dir) / SOURCE_FILES[source], source)
        if status == OK:
            try:
                picked, left_out = _source_alerts(source, entries, now)
            except Exception as exc:     # a record of an unexpected shape never takes the other source with it
                status = f"malformed: {type(exc).__name__}: {exc}"
            else:
                alerts.extend(picked)
                excluded.extend(left_out)
        sources[source] = status
    if len(unknown_sources(sources)) == len(SOURCE_ORDER):
        return None, sources, []
    return alerts, sources, excluded


def _source_alerts(source, entries, now):
    picked, excluded, words = [], [], {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        text = (entry.get("text") or "").strip()
        detail_until, until = _validity(source, entry)
        current = (entry.get("reminder") if detail_until is not None and detail_until > now
                   else entry.get("reminder_stale")) if source == "nws" else ""
        reminder = " ".join(str(current or "").split())
        if not text and not reminder:
            continue
        key = _entry_key(source, entry)
        if until is None:
            excluded.append((source, key, "no authoritative expiration"))
            continue
        if until <= now:
            excluded.append((source, key, f"expired {format_ts(until)}"))
            continue
        if text and (detail_until is None or detail_until <= now):
            text = ""                       # the description is no longer current; a reminder may still be
        if source == "nws" and text and nws_repeated_body(entry, words):
            # NWS siblings (e.g. an Extreme Heat Warning and Watch with one text) are read once, by the first
            # in snapshot order; the other reads once that has ended (each keeps its reminder).
            excluded.append((source, key, "same text as an earlier alert"))
            text = ""
        if not text and not reminder:
            continue
        picked.append({"source": source, "key": key, "event": entry.get("event") or "",
                       "text": text, "deadline": detail_until if text else None,
                       "reminder": reminder, "until": until,
                       "material": _material(source, entry, (entry.get("text") or "").strip())})
    if source == "amber":
        # Feed order is not meaningful; NWS order is the poller's deterministic severity order.
        picked.sort(key=lambda a: (a["event"], a["key"]))
    return picked, excluded


def nws_body_key(entry):
    """What an NWS entry says beyond its own opening ("A Tornado Warning is in effect for ... until ..."),
    whitespace and case normalized: two events with the same are siblings whose one text says everything (e.g. an
    Extreme Heat Warning and Watch).  Any other difference -- a location, or a protective instruction -- is
    information of its own.  iWeather entries keep it as ``description``; for an earlier entry it is the text without
    its declaration.  Empty (never shared) for a single sentence: that holds nothing that shows the two belong
    together."""
    if "description" in entry:
        body = " ".join(str(entry.get("description") or "").split()).lower()
        # The same description in different areas still has an independent
        # opening and deadline. Only consolidate siblings covering the same areas.
        return (body, tuple(sorted(entry.get("areas") or ()))) if re.sub(r"^[^.]*\.?\s*", "", body) else ""
    text = " ".join(str(entry.get("text") or "").split()).lower()
    if not re.sub(r"^[^.]*\.?\s*", "", text):
        return ""
    event = re.escape(" ".join(str(entry.get("event") or "").split()).lower())
    return re.sub(rf"^an? {event} is in effect\.\s*", "", text)


def nws_segment_text(text, key, seen):
    """Speak each segment's opening but give an identical body once per event in this recording."""
    opening, separator, body = text.partition(". ")
    if not key or not separator or not body:
        return text
    identity = (key, body)
    if identity in seen:
        return opening + "."
    seen.add(identity)
    return text


def nws_repeated_body(entry, seen):
    """Suppress redundant sibling descriptions, retaining distinct deadlines of one event."""
    body = nws_body_key(entry)
    if not body:
        return False
    identity = (entry.get("key"), entry.get("ends") or entry.get("expires"),
                entry.get("detail_until"), entry.get("valid_until"))
    previous = seen.setdefault(body, [])
    if any(other[0] != identity[0] or other == identity for other in previous):
        return True
    previous.append(identity)
    return False


FULL, REMINDER = "full", "reminder"


def item(alert, kind):
    return {"source": alert["source"], "key": alert["key"], "kind": kind,
            "text": alert["text"] if kind == FULL else alert["reminder"]}


def full_items(alerts):
    """The items reading the full description of every alert that has one (an announcement of all of them)."""
    return [item(a, FULL) for a in alerts or () if a.get("text")]


def item_deadline(alert, kind):
    return alert["deadline"] if kind == FULL else alert["until"]


def content_fingerprint(items):
    """Identity of what a generation says: [source, alert identity, kind, exact text] in spoken order ("" =
    nothing)."""
    if not items:
        return ""
    canonical = json.dumps([[i["source"], i["key"], i.get("kind", FULL), i["text"]] for i in items],
                           separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def same_material(recorded, material):
    """Is ``material`` what ``recorded`` already said?  Every part equal, except that fewer areas say nothing new
    (an added area is new)."""
    if not isinstance(recorded, dict) or not isinstance(material, dict) or not material:
        return False
    if any(recorded.get(k) != material.get(k) for k in set(recorded) | set(material) if k != "ugc"):
        return False
    return set(material.get("ugc") or ()) <= set(recorded.get("ugc") or ())


def alert_id(alert):
    return f"{alert['source']}|{alert['key']}"


def covered(alert, announced):
    """Has this alert's full description, as it is now, already aired (``announced``: the state's record)?"""
    records = announced.get(alert_id(alert), ()) if isinstance(announced, dict) else ()
    return isinstance(records, list) and any(
        isinstance(r, dict) and same_material(r.get("material"), alert["material"]) for r in records)


def awaiting_announcement(state, alerts):
    """The current alerts whose full description has not aired and that the generation does not read: a new or
    materially changed alert waiting for the coordinator's replacement."""
    items = state.get("items") if isinstance(state.get("items"), list) else []
    read = {(i.get("source"), i.get("key"), i.get("text")) for i in items
            if isinstance(i, dict) and i.get("kind") == FULL}
    return [a for a in alerts if a["text"] and (a["source"], a["key"], a["text"]) not in read
            and not covered(a, state.get("announced"))]


def items_current(items, alerts):
    """Is every item still exactly what the current alerts say -- the same alert, with the same description (still
    current) or the same reminder (the alert still in effect)?"""
    if not isinstance(items, list) or not items:
        return False
    said = {(a["source"], a["key"], FULL, a["text"]) for a in alerts if a["text"]}
    said |= {(a["source"], a["key"], REMINDER, a["reminder"]) for a in alerts if a.get("reminder")}
    return all(isinstance(i, dict) and (i.get("source"), i.get("key"), i.get("kind"), i.get("text")) in said
               for i in items)


def disabled_sources(state):
    """Sources the coordinator recorded as explicitly disabled for the current generation."""
    recorded = state.get("sources") if isinstance(state, dict) else None
    return tuple(s for s, status in (recorded or {}).items() if status == DISABLED)


@dataclass(frozen=True)
class PlaybackDecision:
    allowed: bool
    reason: str | None = None
    published_at: datetime | None = None
    generation: int | None = None


def playback_decision(state, identity, now: datetime, data_dir=None, disabled=()) -> PlaybackDecision:
    """May the CURRENT published announcement begin playback now?  Database- and network-free.

    Fails closed: a missing/unknown record, an inactive or expired generation, a file that is not the one the
    record describes, or -- when ``data_dir`` is given -- source snapshots whose effective spoken content at
    ``now`` is no longer the content this generation was rendered from (a cancellation, update or expiry
    committed by a poller and not yet republished) never authorizes playback.  Items of a source that cannot be
    read now are not checked against it: they stand until ``valid_until``, which bounds every item.  ``disabled``
    names sources switched off now; a generation that says anything from one is refused, whatever its snapshot
    holds and before the coordinator has replaced it."""
    if not isinstance(state, dict) or state.get("schema") != SCHEMA_VERSION:
        return PlaybackDecision(False, "no combined Weather/AMBER alert state")
    generation = state.get("generation")
    if not state.get("active"):
        return PlaybackDecision(False, f"no Weather/AMBER alert is active (generation {generation})")
    valid_until = parse_ts(state.get("valid_until"))
    if valid_until is None:
        return PlaybackDecision(False, f"alert generation {generation} has no validity deadline")
    if now >= valid_until:
        return PlaybackDecision(False, f"alert generation {generation} expired at {state.get('valid_until')}")
    published_at = parse_ts(state.get("published_at"))
    if published_at is None:
        return PlaybackDecision(False, f"alert generation {generation} has no publication time")
    expected = state.get("audio")
    if not isinstance(expected, dict) or identity is None or (
        identity.get("size"), identity.get("mtime_ns")
    ) != (expected.get("size"), expected.get("mtime_ns")):
        return PlaybackDecision(
            False, f"published alert audio is not the audio of generation {generation} (publication pending)"
        )
    if data_dir is not None:
        alerts, sources, _excluded = effective_alerts(
            data_dir, now, disabled=set(disabled_sources(state)) | set(disabled))
        items = state.get("items")
        if not isinstance(items, list) or not items:
            return PlaybackDecision(False, f"alert generation {generation} records nothing it says")
        unknown = unknown_sources(sources)
        checkable = [i for i in items if not (isinstance(i, dict) and i.get("source") in unknown)]
        if checkable and not items_current(checkable, alerts or []):
            return PlaybackDecision(
                False, f"alert sources changed since generation {generation} was published (replacement pending)"
            )
        waiting = awaiting_announcement(state, alerts or [])
        if waiting:
            return PlaybackDecision(
                False, f"alert sources changed since generation {generation} was published: "
                       f"{waiting[0]['event'] or waiting[0]['key']} is not in it yet (replacement pending)"
            )
    return PlaybackDecision(True, None, published_at, generation)


@contextmanager
def shared_publication_lock(lock_path):
    """Try the Weather sidecar before the generic fence, holding it through file open.

    It excludes Weather publishers, including legacy ones. The generic lock is separately
    required to exclude asynchronous recovery. A busy sidecar returns False immediately.
    """
    fd = os.open(str(lock_path), os.O_RDONLY | os.O_CREAT | os.O_CLOEXEC, 0o644)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)
