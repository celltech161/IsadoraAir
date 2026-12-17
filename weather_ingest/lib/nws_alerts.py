"""NWS active alerts: retrieval, validation, reconciliation and expiry-aware derived outputs.

Used by update_local_wx_data.py (the poller) and, for the derived outputs, by wx_alert_beep.py, wx_forecast.py and
current_temp.py.  No Django, no module-level configuration and no side effects on import.  Rules and their reasons:
docs/WEATHER_ALERT_COMBINED.md, "Multi-county NWS alerts".

Vocabulary:

* message  -- one NWS CAP message, identified by its CAP id.
* event    -- one NWS event, identified by its VTEC office.phenomenon.significance.number (the snapshot "key").
* segment  -- one live message of an event.  NWS often describes one event with several live messages that cover
  different areas with different details, so an event is never reduced to a single message.
* complete -- the answer was fully understood, so an alert that is absent from it is over.
* evidence -- a message whose CAP fields are all valid.  Only evidence can replace or cancel another message, only in
  the areas (UGC codes, as NWS issued them) both messages name, and only for the events that its valid VTEC elements
  or its explicit references name.
* history  -- the evidence of earlier answers, kept in a file, so an older message cannot bring back what a newer one
  ended, whatever the later answers contain.
"""
from __future__ import annotations

import json
import re
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from isadoraair import nws_counties, wx_alert_state  # noqa: E402

# ---------------- RETRIEVAL ----------------

ALERTS_URL = "https://api.weather.gov/alerts/active?zone="

#: Wall-clock limit for the whole retrieval: every attempt (name lookup, connection, headers, body) and every delay.
FETCH_BUDGET_SECONDS = 45
ATTEMPT_SECONDS = 12
RETRY_DELAYS = (5, 10)
MAX_BODY_BYTES = 32 * 1024 * 1024

#: Failure kinds (also in weather/diagnostics.py; a test pins the two together).
UPSTREAM, LOCAL, CONFIG, PARTIAL = "upstream", "local", "config", "partial"


class AlertFetchError(Exception):
    def __init__(self, message, *, kind=UPSTREAM, status_code=None, transient=False):
        super().__init__(message)
        self.kind, self.status_code, self.transient = kind, status_code, transient


def alerts_url(codes):
    """One comma-separated, sorted, duplicate-free ``zone`` parameter.  NWS answers with the union.  A repeated
    ``zone=A&zone=B`` must never be used: NWS silently honors only the last one."""
    codes = sorted(set(codes))
    if not codes:
        raise AlertFetchError("no county is configured", kind=CONFIG)
    return ALERTS_URL + ",".join(codes)


def _attempt(get, url, seconds):
    """One request with a genuine wall-clock limit.

    Socket timeouts bound single operations only: a name lookup, several addresses or a slowly dripping body can
    exceed them together.  The request therefore runs in a daemon thread that is abandoned at the limit."""
    box, deadline = {}, time.monotonic() + seconds

    def run():
        try:
            response = get(url, timeout=seconds, stream=True)
            try:
                box["status"] = response.status_code
                if response.status_code == 200:
                    chunks, size = [], 0
                    for chunk in response.iter_content(65536):
                        size += len(chunk)
                        if size > MAX_BODY_BYTES:
                            raise AlertFetchError("the answer is too large", status_code=200)
                        if time.monotonic() > deadline:
                            return
                        chunks.append(chunk)
                    box["body"] = b"".join(chunks)
            finally:
                response.close()
        except Exception as exc:
            box["error"] = exc

    worker = threading.Thread(target=run, name="nws-alerts-fetch", daemon=True)
    worker.start()
    worker.join(max(0.0, deadline - time.monotonic()))
    result = dict(box)
    status, error = result.get("status"), result.get("error")
    if isinstance(error, AlertFetchError):
        raise error
    if error is not None:
        raise AlertFetchError(f"{type(error).__name__}: {error}", status_code=status,
                              transient=isinstance(error, (requests.ConnectionError, requests.Timeout,
                                                           requests.exceptions.ChunkedEncodingError)))
    if "body" in result:
        return result["body"]
    if status is None or status == 200:
        raise AlertFetchError(f"no complete answer within {seconds:.0f} s", status_code=status, transient=True)
    raise AlertFetchError(f"HTTP {status}", status_code=status, transient=status == 429 or status >= 500,
                          kind=CONFIG if status == 400 else UPSTREAM)


def fetch_alerts(get, codes, *, budget=None, sleep=time.sleep, log=None):
    """The raw body of one combined request, or AlertFetchError.  Transient failures are retried inside the budget;
    HTTP 400 (NWS refuses the county list) and every other answer are not."""
    url = alerts_url(codes)
    deadline = time.monotonic() + (FETCH_BUDGET_SECONDS if budget is None else budget)
    delays = list(RETRY_DELAYS)
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise AlertFetchError("the retrieval time limit was reached", transient=True)
        try:
            return _attempt(get, url, min(ATTEMPT_SECONDS, remaining))
        except AlertFetchError as exc:
            if not exc.transient or not delays or deadline - time.monotonic() <= delays[0]:
                raise
            delay = delays.pop(0)
            if log is not None:
                log.info("NWS alerts request failed (%s); retrying in %s s.", exc, delay)
            sleep(delay)


def parse_envelope(body):
    """``(features, incomplete)``.  ``incomplete`` says why absence proves nothing, or is None.

    Anything that is not an alert FeatureCollection raises: it says nothing about alerts, and an HTTP 200 without a
    feature list is never an all-clear."""
    try:
        data = json.loads(body)
    except (ValueError, RecursionError) as exc:
        raise AlertFetchError(f"unreadable answer: {exc}", status_code=200) from exc
    if not isinstance(data, dict) or data.get("type") != "FeatureCollection" or not isinstance(
            data.get("features"), list):
        raise AlertFetchError("the answer is not an alert list (no FeatureCollection with features)", status_code=200)
    if "pagination" not in data:
        return data["features"], None
    if _valid_pagination(data["pagination"]):
        return data["features"], "the answer has further pages"
    return data["features"], "the pagination information is not valid"


def _valid_pagination(value):
    """The NWS schema's PaginationInfo: exactly one member, ``next``, the address of a further page.  A complete answer
    has no pagination member at all, so nothing else in its place can prove that the answer is complete."""
    if not isinstance(value, dict) or set(value) != {"next"} or not isinstance(value["next"], str):
        return False
    try:
        parts = urlsplit(value["next"])
        return (parts.scheme in ("http", "https") and bool(parts.hostname)
                and not re.search(r"[^!-~]", value["next"]))
    except ValueError:
        return False


# ---------------- MESSAGES ----------------

_UGC_RE = re.compile(r"^[A-Z]{2}[CZ][0-9]{3}$")
_SAME_RE = re.compile(r"^[0-9]{6}$")
#: One whole P-VTEC element (NWSI 10-1703, 2.1 and appendix A).  An element that does not match completely says nothing.
_VTEC_RE = re.compile(r"/([OTEX])\.(NEW|CON|EXT|EXA|EXB|UPG|CAN|EXP|COR|ROU)\.([A-Z]{4}\.[A-Z]{2}\.[WAYSFON]\.[0-9]{4})"
                      r"\.([0-9]{6}T[0-9]{4}Z)-([0-9]{6}T[0-9]{4}Z)/")
#: A damaged element that still plainly reads as an ending, or as not operational: no reason to announce its message.
_VTEC_NOT_LIVE_RE = re.compile(r"/(?:[TEX]\.|O\.(?:CAN|EXP|UPG)\.)")
_VTEC_OPEN_TIME = "000000T0000Z"      # already begun, or until further notice
_SIGNIFICANCE = {"warning": "W", "watch": "A", "advisory": "Y", "statement": "S"}
VTEC_KEY_RE = re.compile(r"^[A-Z]{4}\.[A-Z]{2}\.[A-Z]\.[0-9]{4}$")
#: VTEC actions meaning "no longer in effect" (cancelled, expired, or upgraded into a different product).
_ENDED_ACTIONS = frozenset({"CAN", "EXP", "UPG"})
_STATUSES = frozenset({"actual", "exercise", "system", "test", "draft"})
_TYPES = frozenset({"alert", "update", "cancel", "ack", "error"})


@dataclass(eq=False)
class Message:
    id: str | None
    event: str
    key: str | None = None            # VTEC identity it is announced under; None when the message has none
    events: frozenset = frozenset()   # every VTEC event it says is in effect
    closes: frozenset = frozenset()   # every VTEC event it ends (CAN, EXP, UPG) in its areas
    sent: datetime | None = None
    sent_raw: str | None = None
    expires: str | None = None
    ends: str | None = None
    ugc: frozenset = frozenset()
    same: tuple = ()
    references: frozenset = frozenset()
    supersedes: frozenset = frozenset()   # the references that may end or replace the message they name
    damaged: bool = False             # some VTEC element is unreadable
    ended: str | None = None          # why it is not in effect, regardless of time
    evidence: bool = False
    issues: list = field(default_factory=list)
    headline: str | None = None
    text: str | None = None
    text_core: str | None = None
    props: dict | None = None         # None for an entry carried from the previous snapshot
    matched_before: bool = False      # carried: it covered a monitored county when it was stored
    from_history: bool = False        # only what an earlier message ended; never announced

    @property
    def deadline(self):
        return deadline_of({"expires": self.expires, "ends": self.ends})


def deadline_of(entry):
    """The existing authoritative end of an NWS alert (the one the coordinator and engine apply), or None."""
    return wx_alert_state._entry_deadline("nws", entry)


def in_effect(entry, now):
    """An alert without an authoritative end is not in effect, exactly as for the spoken announcement."""
    deadline = deadline_of(entry)
    return deadline is not None and deadline > now


def _text(value):
    return value.strip() if isinstance(value, str) and value.strip() else None


def parse_message(feature):
    """``(Message | None, issues)``.  A message with issues may still be announced, but it is never evidence and it
    makes the answer incomplete.  None means nothing could be used."""
    p = feature.get("properties") if isinstance(feature, dict) else None
    if not isinstance(p, dict):
        return None, ["an alert without properties"]
    event = _text(p.get("event"))
    if event is None:
        return None, [f"alert {str(p.get('id'))[:80]} has no event name"]
    issues = []
    ident = next((v for v in (_text(p.get("id")), _text(p.get("@id")), _text(feature.get("id"))) if v), None)
    if _text(p.get("id")) is None:
        issues.append("no message id")
    sent_raw = p.get("sent") if isinstance(p.get("sent"), str) else None
    sent = wx_alert_state.parse_ts(sent_raw)
    if sent is None:
        issues.append("no usable sent time")
    times = {}
    for name in ("expires", "ends"):
        value = p.get(name)
        usable = wx_alert_state.parse_ts(value) is not None
        times[name] = value if usable else None
        if not usable and (name == "expires" or value is not None):
            issues.append(f"no usable {name} time")
    status = (_text(p.get("status")) or "").lower()
    message_type = (_text(p.get("messageType")) or "").lower()
    if status not in _STATUSES:
        issues.append("unknown status")
    if message_type not in _TYPES:
        issues.append("unknown message type")

    geocode = p.get("geocode") if isinstance(p.get("geocode"), dict) else {}
    raw_ugc = geocode.get("UGC") if isinstance(geocode.get("UGC"), list) else []
    ugc = frozenset(u for u in raw_ugc if isinstance(u, str) and _UGC_RE.match(u))
    if not ugc or len(ugc) != len({str(u) for u in raw_ugc}):
        issues.append("no usable area codes")
    raw_same = geocode.get("SAME") if isinstance(geocode.get("SAME"), list) else []
    same = tuple(sorted({s for s in raw_same if isinstance(s, str) and _SAME_RE.match(s)}))

    references, raw_references = set(), p.get("references")
    if raw_references is not None and not isinstance(raw_references, list):
        issues.append("unreadable references")
        raw_references = []
    for reference in raw_references or []:
        target = _text(reference.get("identifier")) if isinstance(reference, dict) else None
        if target is None:
            issues.append("unreadable references")
        else:
            references.add(target)

    for name in ("headline", "description", "instruction", "areaDesc"):
        if p.get(name) is not None and not isinstance(p.get(name), str):
            issues.append(f"{name} is not text")
    if p.get("parameters") is not None and not isinstance(p.get("parameters"), dict):
        issues.append("unreadable parameters")

    parameters = p.get("parameters") if isinstance(p.get("parameters"), dict) else {}
    evidence = not issues
    vtec = _read_vtec(parameters.get("VTEC"))
    if vtec.damaged:
        issues.append("unreadable VTEC")
    key, ended, operational = _primary_event(event, vtec.live), None, True
    if not vtec.live and not vtec.hides_live:
        if vtec.ended:
            key, ended = _primary_event(event, vtec.ended), "VTEC action " + "/".join(sorted(set(vtec.ended.values())))
        elif vtec.other:
            ended, operational = f"VTEC product class {min(vtec.other)}", False
        elif vtec.damaged:
            ended = "unreadable VTEC ending"
    if message_type in ("cancel", "ack", "error"):
        ended = f"messageType {message_type.capitalize()}"
    if status and status != "actual":
        ended = f"status {status.capitalize()}"

    message = Message(
        id=ident, event=event, key=key, events=frozenset(vtec.live), closes=frozenset(vtec.ended), sent=sent,
        sent_raw=sent_raw, expires=times["expires"], ends=times["ends"], ugc=ugc, same=same,
        references=frozenset(references), damaged=bool(vtec.damaged), ended=ended, issues=issues,
        # An unreadable element leaves open which event an update speaks for; a CAP cancellation that names its
        # message needs no VTEC.
        supersedes=frozenset(references if message_type == "cancel" or not vtec.damaged else ()),
        headline=_text(p.get("headline")), props=p,
        evidence=evidence and operational and status == "actual" and message_type in ("alert", "update", "cancel"),
    )
    return message, [f"{event} {ident or '(no id)'}: {issue}" for issue in issues]


@dataclass
class _Vtec:
    live: set = field(default_factory=set)         # event keys in effect
    ended: dict = field(default_factory=dict)      # event key -> CAN, EXP or UPG
    other: set = field(default_factory=set)        # product classes of test and experimental elements
    damaged: int = 0
    hides_live: bool = False                       # a damaged element may have named an event in effect


def _read_vtec(raw):
    """Every element on its own, independent of their order.  A damaged one says nothing about any event and takes
    nothing away from the valid ones, with one exception: an upgrade always comes with the event it upgrades to
    (NWSI 10-1703, 2.1.2), so it ends nothing while that may be the unreadable part."""
    result = _Vtec()
    if raw is None or raw == []:
        return result
    for element in raw if isinstance(raw, list) else [None]:
        match = _VTEC_RE.fullmatch(element.strip()) if isinstance(element, str) else None
        if match is None or not all(_vtec_time(t) for t in match.groups()[3:]) or (
                match[3].endswith(".0000") and match[2] != "ROU"):
            result.damaged += 1
            result.hides_live |= not (isinstance(element, str) and _VTEC_NOT_LIVE_RE.match(element.strip()))
        elif match[1] != "O":
            result.other.add(match[1])
        elif match[2] in _ENDED_ACTIONS:
            result.ended[match[3]] = match[2]
        elif match[2] != "ROU":                    # a routine segment has no event
            result.live.add(match[3])
    if result.hides_live and not result.live:
        result.ended = {key: action for key, action in result.ended.items() if action != "UPG"}
    for key in result.live & set(result.ended):    # contradictory: it stays in effect
        del result.ended[key]
    return result


def _vtec_time(value):
    if value == _VTEC_OPEN_TIME:
        return True
    try:
        datetime.strptime(value, "%y%m%dT%H%MZ")
        return True
    except ValueError:
        return False


def _primary_event(name, keys):
    """The event a message is announced under: the one whose significance its CAP event name states."""
    significance = _SIGNIFICANCE.get(name.split()[-1].lower())
    return min(keys, key=lambda key: (key.split(".")[2] != significance, key), default=None)


def _content(message):
    """What makes two copies of one message id the same message (list order and link fields do not)."""
    p = message.props or {}
    parameters = p.get("parameters") if isinstance(p.get("parameters"), dict) else {}
    return json.dumps([message.event, message.sent_raw, message.expires, message.ends, p.get("status"),
                       p.get("messageType"), sorted(message.ugc), message.same, sorted(message.references),
                       p.get("headline"), p.get("description"), p.get("instruction"), p.get("areaDesc"),
                       parameters.get("VTEC"), parameters.get("NWSheadline")], default=str, sort_keys=True)


def _order(message):
    return (message.key or "", message.id or "", message.sent_raw or "", message.event, message.text or "",
            _content(message))


def merge_repeats(messages):
    """``(messages, issues)``: one copy per message id, in an order independent of the feed.

    Copies of one id with different content cannot be told apart, so every version is kept, none is evidence, and
    the conflict is reported."""
    by_id, unique, issues = {}, [], []
    for message in sorted(messages, key=_order):
        if message.id is None or message.props is None:          # nothing to compare a carried alert with
            unique.append(message)
            continue
        by_id.setdefault(message.id, {}).setdefault(_content(message), message)
    for ident, versions in by_id.items():
        unique.extend(versions.values())
        if len(versions) > 1:
            issues.append(f"message {ident} was received with {len(versions)} different contents")
            for message in versions.values():
                message.evidence = False
    return unique, issues


def reconcile(messages):
    """``(live, issues)``: ``live`` is ``[(message, areas)]`` for every message that still says something.

    A message loses an area only to evidence that names the same area code, is newer, and speaks about the same VTEC
    event -- by ending it or by restating it -- or, where one side has no VTEC identity, references the message.  Areas
    are compared as NWS issued them, never per county: a county can contain several forecast zones, and cancelling
    one of them leaves the rest of the county under the warning.  A message about several events keeps an area while
    one of them is still in effect there.  Whatever cannot be decided keeps the alert."""
    messages, issues = merge_repeats(messages)
    live = []
    for message in messages:
        if message.ended:
            continue
        left = {event: set(message.ugc) for event in message.events or (None,)}
        for other in messages:
            if other is message or not other.evidence or not (other.ugc & message.ugc):
                continue
            named = message.id is not None and message.id in other.supersedes
            if message.sent is None and not named:
                continue
            for event, areas in left.items():
                ends = event in other.closes
                if not (ends or (named and _same_subject(other, event)) or (
                        not other.ended and event in other.events)):
                    continue
                if message.sent is None or other.sent > message.sent:
                    areas -= other.ugc
                elif (ends or other.ended) and other.sent == message.sent and not other.from_history:
                    issues.append(f"{message.event} {message.key or message.id}: an equally old message ends the same "
                                  "area; the alert is kept")
        areas = frozenset().union(*left.values())
        if areas or not message.ugc:
            live.append((message, areas))
    return live, sorted(set(issues))


def _same_subject(other, event):
    """May ``other``, which references a message about ``event`` (None: no VTEC identity), speak for it?  Where both
    have VTEC, only for an event that both name."""
    stated = other.events | other.closes
    return event is None or not stated or event in stated


# ---------------- HISTORY ----------------

HISTORY_FILENAME = "nws_alert_history.json"
#: How long an ending is remembered after it was sent: until no older message about it can still be in effect.  NWS
#: messages expire at most about 30 hours after they were sent (recorded national answers); an ending with a later
#: stated end is kept until then, but never longer than the maximum.
HISTORY_RETENTION, HISTORY_MAXIMUM = timedelta(days=7), timedelta(days=30)
HISTORY_LIMIT = 5000                  # records; far above what 50 counties can produce in that time
_CLOCK_TOLERANCE = timedelta(hours=1)


def _history_message(record, now):
    """A stored record as the message that ends what it ended, or None when the record is unusable or outdated.

    A message that declared an event in effect ends it once its own stated end has passed: an older message cannot
    extend it.  Until then it ends only what it ended explicitly -- the alert itself is in the snapshot, and an older
    version of it must remain usable should that be lost."""
    try:
        def texts(name, pattern=None):
            values = record[name]
            if not isinstance(values, list) or not all(isinstance(v, str) and v and (
                    pattern is None or pattern.match(v)) for v in values):
                raise ValueError(name)
            return frozenset(values)
        sent = wx_alert_state.parse_ts(record["sent"])
        over = wx_alert_state.parse_ts(record["over"])
        events, closes = texts("events", VTEC_KEY_RE), texts("closes", VTEC_KEY_RE)
        ugc, supersedes = texts("ugc", _UGC_RE), texts("supersedes")
        ident = _text(record["id"])
        if ident is None or sent is None or over is None or not ugc or not isinstance(record["ended"], bool):
            return None
    except (KeyError, TypeError, ValueError):
        return None
    if sent > now + _CLOCK_TOLERANCE or now >= min(max(sent + HISTORY_RETENTION, over), sent + HISTORY_MAXIMUM):
        return None
    if not record["ended"]:
        if over <= now:
            closes |= events
        else:
            supersedes = frozenset()
    return Message(id=ident, event="", events=events, closes=closes, sent=sent, sent_raw=record["sent"], ugc=ugc,
                   supersedes=supersedes, ended="history", evidence=True, from_history=True)


def read_history(path):
    """``(records, problem)``, records as stored.  A missing file is an empty history (first poll after the upgrade).
    An unusable file or record ends nothing: then an older message can bring an ended alert back, which is the safe
    direction, and the next answers rebuild the history."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return [], None
    except (OSError, ValueError, RecursionError) as exc:
        return [], f"{type(exc).__name__}: {exc}"
    records = data.get("messages") if isinstance(data, dict) and data.get("schema") == 1 else None
    if not isinstance(records, list):
        return [], "not a message history"
    return records, None


def history_messages(records, now):
    return [m for m in (_history_message(r, now) for r in records) if m is not None]


def update_history(records, messages, now):
    """The records to keep after an answer: its evidence added, outdated and unusable records dropped."""
    merged = {r["id"]: r for r in records if _history_message(r, now) is not None}
    for m in messages:
        if m.evidence and m.props is not None and (m.events or m.closes or m.supersedes):
            merged[m.id] = {"id": m.id, "sent": m.sent_raw, "over": m.ends or m.expires, "ended": bool(m.ended),
                            "events": sorted(m.events), "closes": sorted(m.closes), "ugc": sorted(m.ugc),
                            "supersedes": sorted(m.supersedes)}
    kept = [r for r in merged.values() if _history_message(r, now) is not None]
    kept.sort(key=lambda r: (wx_alert_state.parse_ts(r["sent"]), r["id"]))
    return kept[-HISTORY_LIMIT:]


# ---------------- SNAPSHOT ----------------

def monitored_counties(ugc, same, codes):
    """The monitored codes this alert covers.  Zone-based alerts name their counties only through SAME codes, which
    belong to the whole message: after some of its zones were ended this can name a county too many, never one too
    few."""
    zone_states = {code[:2] for code in ugc if code[2] == "Z"}
    matched = []
    for code in sorted(set(codes)):
        try:
            county = nws_counties.same_code(code)
        except nws_counties.CatalogueError:
            county = None
        if code in ugc or (county in same and (not ugc or code[:2] in zone_states)):
            matched.append(code)
    return matched


def outside(ugc, same, codes):
    """Is this area provably none of the monitored counties?  For what is left of a partly ended alert, and for a
    carried one that did match before; NWS itself selected every other message."""
    return bool(ugc) and not monitored_counties(ugc, same, codes) and all(
        nws_counties.is_forecast_zone(code) or nws_counties.same_code(code) for code in codes)


def previous_keys(entries):
    """``{message id: spoken key}`` of the previous snapshot, for events without VTEC identity."""
    keys = {}
    for entry in all_entries(entries):
        key = str(entry.get("key") or "")
        if not key or VTEC_KEY_RE.match(key):
            continue
        keys[key] = key                                          # r0165: the key is the message id itself
        for segment in _segments(entry):
            if isinstance(segment.get("id"), str):
                keys[segment["id"]] = key
    return keys


def spoken_key(message, known):
    """The snapshot key.  Without VTEC it is the message id, and an update keeps the key of the message it
    references, so an unchanged re-issue is not announced again.  Two messages are never treated as one event
    because their sender, event name or text agree."""
    if message.key:
        return message.key
    for ident in [message.id, *sorted(message.references)]:
        if ident in known:
            return known[ident]
    return message.id or message.event


def build_entries(live, codes, known_keys):
    """Snapshot entries (unordered) of live messages that have spoken text.

    Segments of one event with the same text become one entry valid until the last of them ends; each segment's own
    area and deadline stays in ``segments``.  ``ugc``/``counties``/``segments`` are metadata: the spoken
    fingerprint uses only key and text."""
    groups = {}
    for message, areas in live:
        groups.setdefault((spoken_key(message, known_keys), message.text), []).append((message, areas))
    entries = []
    for (key, text), members in groups.items():
        members.sort(key=lambda m: (m[0].id or "", m[0].sent_raw or ""))
        earliest = datetime.min.replace(tzinfo=timezone.utc)
        longest = max((m for m, _ in members), key=lambda m: m.deadline or earliest)
        segments = [{"id": m.id, "sent": m.sent_raw, "ugc": sorted(areas), "same": list(m.same),
                     "counties": monitored_counties(areas, m.same, codes), "expires": m.expires, "ends": m.ends,
                     **several_events(m)}
                    for m, areas in members]
        entries.append({
            "event": min(m.event for m, _ in members), "text": text,
            "text_core": min(m.text_core or "" for m, _ in members), "key": key,
            "expires": longest.expires, "ends": longest.ends,
            "ugc": sorted({u for s in segments for u in s["ugc"]}),
            "counties": sorted({c for s in segments for c in s["counties"]}),
            "segments": segments,
        })
    return entries


def several_events(message):
    """The stored events of the rare message about more than one; ``key`` alone names the usual single one."""
    return {"events": sorted(message.events)} if len(message.events) > 1 else {}


def _segments(entry):
    segments = entry.get("segments")
    return [s for s in segments if isinstance(s, dict)] if isinstance(segments, list) else []


def all_entries(entries):
    """Entries plus the siblings each one absorbed (same spoken body under another event)."""
    for entry in entries or ():
        if isinstance(entry, dict):
            yield entry
            absorbed = entry.get("absorbed")
            for sibling in absorbed if isinstance(absorbed, list) else ():
                if isinstance(sibling, dict):
                    yield sibling


def effective_entries(entries, now):
    """Snapshot entries in effect at ``now``, in spoken order.  An ended entry is replaced by a sibling it absorbed
    that is still in effect."""
    result = []
    for entry in entries or ():
        if isinstance(entry, dict):
            result.extend([e for e in all_entries([entry]) if in_effect(e, now)][:1])
    return result


def carried_messages(entries, outputs, now):
    """The previous unexpired alerts as messages, for an answer that cannot prove they are over.

    An entry written before this release has no area or message identity, so only an equal current text can replace
    it; otherwise it stays until its own end or the next complete answer."""
    headlines = {o.get("id"): o.get("headline_raw") for o in outputs or () if o.get("id")}
    carried = []
    for entry in all_entries(entries):
        key = str(entry.get("key") or "")
        vtec = key if VTEC_KEY_RE.match(key) else None
        legacy = [{"id": None if vtec else key or None, "expires": entry.get("expires"), "ends": entry.get("ends")}]
        for segment in _segments(entry) or legacy:
            if not _text(entry.get("text")) or not in_effect(segment, now):
                continue
            carried.append(_carried(segment, entry.get("event"), vtec, headlines.get(segment.get("id")),
                                    entry["text"], entry.get("text_core")))
    for output in outputs or ():
        if not output.get("spoken") and in_effect(output, now):
            key = str(output.get("key") or "")
            carried.append(_carried(output, output.get("event"), key if VTEC_KEY_RE.match(key) else None,
                                    output.get("headline_raw")))
    return carried


def _carried(source, event, vtec, headline, text=None, text_core=None):
    def codes(name):
        value = source.get(name)
        return sorted({c for c in value if isinstance(c, str)}) if isinstance(value, list) else []
    sent_raw = source.get("sent") if isinstance(source.get("sent"), str) else None
    message = Message(id=_text(source.get("id")), event=str(event or ""), key=vtec, sent_raw=sent_raw,
                      sent=wx_alert_state.parse_ts(sent_raw), expires=source.get("expires"), ends=source.get("ends"),
                      ugc=frozenset(codes("ugc")), same=tuple(codes("same")), headline=headline, text=text,
                      text_core=text_core)
    message.events = frozenset(c for c in codes("events") if VTEC_KEY_RE.match(c)) or frozenset([vtec] if vtec else ())
    message.evidence = bool(message.id and message.sent and message.ugc)
    message.matched_before = bool(codes("counties"))
    return message


def merge_carried(messages, carried):
    """Current messages plus every carried one the answer does not itself contain in usable form."""
    current = {m.id for m in messages if m.evidence and not m.damaged}
    texts = {(m.key, m.text) for m in messages if m.text and not m.ended}
    return messages + [c for c in carried if not (c.id and c.id in current)
                       and not (not c.ugc and c.text and (c.key, c.text) in texts)]


# ---------------- DERIVED OUTPUTS (beep, forecast and temperature wording) ----------------

OUTPUTS_FILENAME = "nws_alert_outputs.json"
#: The plain alert.txt/warn.txt markers carry no expiry.  They are used only until the first poll after an upgrade
#: has written OUTPUTS_FILENAME, and only while this fresh, so they can never outlive an outage.
LEGACY_MARKER_FRESH_SECONDS = 15 * 60


def read_outputs(path):
    """The alert records, or None when the file is missing or unusable."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    alerts = data.get("alerts") if isinstance(data, dict) else None
    if not isinstance(alerts, list) or not all(isinstance(a, dict) for a in alerts):
        return None
    return alerts


def legacy_marker_current(path, now):
    """Is a pre-upgrade marker file present and recent enough to trust?"""
    try:
        modified = datetime.fromtimestamp(Path(path).stat().st_mtime, timezone.utc)
    except OSError:
        return False
    return abs(now - modified) <= timedelta(seconds=LEGACY_MARKER_FRESH_SECONDS)


def beep_active(alerts, now):
    return any(a.get("beep") is True and in_effect(a, now) for a in alerts)


def current_headlines(alerts, now):
    """Cleaned headlines in effect, in stored order: every different one per watch/warning event, and the newest
    per event name for everything else (the existing temperature-announcement policy; of two equally new ones, the
    one that ends last)."""
    alerts = [a for a in alerts if in_effect(a, now) and _text(a.get("headline"))]
    newest = {}
    for a in alerts:
        if not a.get("spoken"):
            rank = (wx_alert_state.parse_ts(a.get("sent")) or datetime.min.replace(tzinfo=timezone.utc),
                    wx_alert_state.parse_ts(a.get("ends")) or deadline_of(a), a["headline"])
            if a.get("event") not in newest or rank > newest[a.get("event")][0]:
                newest[a.get("event")] = (rank, a)
    seen, result = set(), []
    for a in alerts:
        if a.get("spoken"):
            identity = (a.get("key"), a["headline"])
            if identity not in seen:
                seen.add(identity)
                result.append(a["headline"])
        elif newest[a.get("event")][1] is a:
            result.append(a["headline"])
    return result


def active_headlines(data_dir, legacy_path, now):
    """What the temperature announcement may mention now, as the comma-separated text it has always parsed."""
    alerts = read_outputs(Path(data_dir) / OUTPUTS_FILENAME)
    if alerts is not None:
        return ", ".join(current_headlines(alerts, now))
    if not legacy_marker_current(legacy_path, now):
        return ""
    try:
        return Path(legacy_path).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def beep_due(data_dir, legacy_path, now):
    """Is a configured beep event in effect now?"""
    alerts = read_outputs(Path(data_dir) / OUTPUTS_FILENAME)
    return beep_active(alerts, now) if alerts is not None else legacy_marker_current(legacy_path, now)
