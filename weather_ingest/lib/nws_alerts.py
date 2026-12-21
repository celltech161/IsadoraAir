"""NWS active alerts: retrieval, validation, within-answer reconciliation and the one alert snapshot.

Used by update_local_wx_data.py (the poller) and, for the derived outputs, by wx_alert_beep.py, wx_forecast.py and
current_temp.py.  No Django, no module-level configuration and no side effects on import.  Rules and their reasons:
docs/WEATHER_ALERT_COMBINED.md, "iWeather NWS alerts".

Vocabulary:

* message  -- one NWS CAP message, identified by its CAP id.
* event    -- one NWS event, identified by its VTEC office.phenomenon.significance.number (the snapshot "key").
* record   -- one entry of the snapshot: the live messages of one event that say the same thing until the same time,
  with the configured areas they cover.  NWS often describes one event with several live messages that cover
  different areas with different details; those stay separate records.
* complete -- the answer was fully understood, so an alert that is absent from it is over.
* evidence -- a message whose CAP fields are all valid.  Only evidence can replace or end another message, only in the
  areas (UGC codes, as NWS issued them) both messages name, and only for the event its valid VTEC or its explicit
  references name.

The snapshot (active_watches_warnings.json) is the only alert state.  Each record carries its own validity:
``detail_until`` (the full description is current; NWS's message expiry) and ``valid_until`` (the event is in effect:
its end, and never more than STALE_CEILING after the last evidence of it, ``evidence_at``).  Every consumer applies
them at the time it reads, so known ends apply during an NWS outage without any rewrite.
"""
from __future__ import annotations

import hashlib
import json
import os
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
from isadoraair import nws_alert_types, nws_counties, wx_alert_state  # noqa: E402  (nws_alert_types: for the poller)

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
    elements: tuple = ()              # its valid VTEC elements; identify() turns them into events and closes
    sent: datetime | None = None
    sent_raw: str | None = None
    expires: str | None = None
    ends: str | None = None
    ugc: frozenset = frozenset()
    same: tuple = ()
    references: frozenset = frozenset()
    supersedes: frozenset = frozenset()   # the references that may end or replace the message they name
    cancel: bool = False              # a CAP cancellation
    damaged: bool = False             # some VTEC element is unreadable
    ended: str | None = None          # why it is not in effect, regardless of time
    evidence: bool = False
    issues: list = field(default_factory=list)
    headline: str | None = None
    description: str | None = None    # what it says, without an opening sentence (the poller composes that)
    description_core: str | None = None   # the same without the instructions
    material_body: str | None = None  # digest of what it says that makes a new announcement worthwhile
    props: dict | None = None
    content: str | None = None        # digest of its content, for telling versions of one id apart
    event_areas: dict = field(default_factory=dict)   # reconcile(): the areas left of each event it keeps in effect

    @property
    def deadline(self):
        return deadline_of({"expires": self.expires, "ends": self.ends})


def deadline_of(entry):
    """The r0165 end of an NWS alert (the earlier of its message expiry and its end), or None."""
    return wx_alert_state._entry_deadline("nws", entry)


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
    if "parameters" in p and not isinstance(p["parameters"], dict):
        issues.append("unreadable parameters")

    parameters = p.get("parameters") if isinstance(p.get("parameters"), dict) else {}
    evidence = not issues
    vtec = _read_vtec(parameters["VTEC"]) if "VTEC" in parameters else _Vtec()
    if vtec.damaged:
        issues.append("unreadable VTEC")
    live, ends = ([e for e in vtec.elements if (e[0] in _ENDED_ACTIONS) == wanted] for wanted in (False, True))
    key, ended, operational = _primary_event(event, live), None, True
    if not live and not vtec.hides_live:
        if ends:
            key, ended = _primary_event(event, ends), "VTEC action " + "/".join(sorted({e[0] for e in ends}))
        elif vtec.other:
            ended, operational = f"VTEC product class {min(vtec.other)}", False
        elif vtec.damaged:
            ended = "unreadable VTEC ending"
    if message_type in ("cancel", "ack", "error"):
        ended = f"messageType {message_type.capitalize()}"
    if status and status != "actual":
        ended = f"status {status.capitalize()}"

    message = Message(
        id=ident, event=event, key=key, elements=tuple(sorted(vtec.elements)), sent=sent, sent_raw=sent_raw,
        expires=times["expires"], ends=times["ends"], ugc=ugc, same=same,
        references=frozenset(references), damaged=bool(vtec.damaged), ended=ended, issues=issues,
        # An unreadable element leaves open which event an update speaks for; a CAP cancellation that names its
        # message needs no VTEC.
        supersedes=frozenset(references if message_type == "cancel" or not vtec.damaged else ()),
        cancel=message_type == "cancel",
        headline=_text(p.get("headline")), props=p,
        evidence=evidence and operational and status == "actual" and message_type in ("alert", "update", "cancel"),
    )
    message.content = hashlib.sha256(_content(message).encode("utf-8")).hexdigest()[:32]
    return message, [f"{event} {ident or '(no id)'}: {issue}" for issue in issues]


@dataclass
class _Vtec:
    elements: set = field(default_factory=set)     # valid operational (action, event key, begin, end)
    other: set = field(default_factory=set)        # product classes of test and experimental elements
    damaged: int = 0
    hides_live: bool = False                       # a damaged element may have named an event in effect


def _read_vtec(raw):
    """The supplied VTEC value, every element on its own and independent of their order.  NWS omits the parameter when
    a message has no VTEC, so anything supplied that is not a list of elements is damaged, also null and an empty
    list.  A damaged element says nothing about any event and takes nothing away from the valid ones, with one
    exception: an upgrade always comes with the event it upgrades to (NWSI 10-1703, 2.1.2), so it ends nothing while
    that may be the unreadable part."""
    result = _Vtec()
    for element in raw if isinstance(raw, list) and raw else [None]:
        match = _VTEC_RE.fullmatch(element.strip()) if isinstance(element, str) else None
        if match is None or not all(_vtec_time(t) for t in match.groups()[3:]) or (
                match[3].endswith(".0000") and match[2] != "ROU"):
            result.damaged += 1
            result.hides_live |= not (isinstance(element, str) and _VTEC_NOT_LIVE_RE.match(element.strip()))
        elif match[1] != "O":
            result.other.add(match[1])
        elif match[2] != "ROU":                    # a routine segment has no event
            result.elements.add(match.groups()[1:])
    if result.hides_live and all(e[0] in _ENDED_ACTIONS for e in result.elements):
        result.elements = {e for e in result.elements if e[0] != "UPG"}
    return result


def _vtec_time(value):
    """Is it a valid time group?  (``_utc`` reads it.)"""
    return value == _VTEC_OPEN_TIME or _utc(value) is not None


def _utc(value):
    """The time of a VTEC time group, or None for the open time, a missing and an invalid value."""
    try:
        return datetime.strptime(value or "", "%y%m%dT%H%MZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _primary_event(name, elements):
    """The event a message is announced under: the one whose significance its CAP event name states."""
    significance = _SIGNIFICANCE.get(name.split()[-1].lower())
    return min((e[1] for e in elements), key=lambda key: (key.split(".")[2] != significance, key), default=None)


def _content(message):
    """What makes two copies of one message id the same message (list order and link fields do not)."""
    p = message.props or {}
    parameters = p.get("parameters") if isinstance(p.get("parameters"), dict) else {}
    return json.dumps([message.event, message.sent_raw, message.expires, message.ends, p.get("status"),
                       p.get("messageType"), sorted(message.ugc), message.same, sorted(message.references),
                       p.get("headline"), p.get("description"), p.get("instruction"), p.get("areaDesc"),
                       parameters.get("VTEC"), parameters.get("NWSheadline")], default=str, sort_keys=True)


def _order(message):
    return (message.key or "", message.id or "", message.sent_raw or "", message.event, message.description or "",
            _content(message))


def merge_repeats(messages):
    """``(messages, issues)``: one copy per message id, in an order independent of the feed.

    Copies of one id with different content cannot be told apart, so every version is kept, none is evidence, and
    the conflict is reported."""
    by_id, unique, issues = {}, [], []
    for message in sorted(messages, key=_order):
        if message.id is None:
            unique.append(message)
            continue
        by_id.setdefault(message.id, {}).setdefault(message.content, message)
    for ident, versions in by_id.items():
        unique.extend(versions.values())
        if len(versions) > 1:
            issues.append(f"message {ident} was received with {len(versions)} different contents")
            for message in versions.values():
                message.evidence = False
    return unique, issues


# ---------------- IDENTITY ----------------

#: A message sent this far in the future (a wrong clock, here or upstream) ends and replaces nothing.
_CLOCK_TOLERANCE = timedelta(hours=1)


def identify(messages, now):
    """Set ``events`` and ``closes`` of all messages: the keys of every event they declare in effect or end."""
    for message in messages:
        message.events = frozenset(e[1] for e in message.elements if e[0] not in _ENDED_ACTIONS)
        # One message that both ends and continues an event: it stays in effect.
        message.closes = frozenset(e[1] for e in message.elements if e[0] in _ENDED_ACTIONS) - message.events
        if message.sent is not None and message.sent > now + _CLOCK_TOLERANCE:
            message.evidence = False


# ---------------- RECONCILIATION (within one answer) ----------------

def reconcile(messages, now):
    """``(live, endings, issues)`` for the messages of one answer.

    ``live`` is ``[(message, areas)]`` for every message that still says something.  A message loses an area only to
    evidence that names the same area code, is newer, and speaks about the same event -- by ending it or by restating
    it -- or references the message (see _by_reference).  Areas are compared as NWS issued them, never per county: a
    county can contain several forecast zones, and ending one of them leaves the rest of the county under the
    warning.  Whatever cannot be decided keeps the alert.

    ``endings`` is ``[message]``: the evidence of this answer, which may also update records of earlier answers
    (``merge_incomplete``)."""
    messages, issues = merge_repeats(messages)
    identify(messages, now)
    by_event, by_reference = {}, {}
    for message in messages:
        if message.evidence:
            for event in message.events | message.closes:
                by_event.setdefault(event, []).append(message)
            for ident in message.supersedes:
                by_reference.setdefault(ident, []).append(message)
    live = []
    for message in messages:
        if message.ended:
            continue
        left = {event: set(message.ugc) for event in message.events or (None,)}
        for event, areas in left.items():
            for other in by_event.get(event, ()):
                ends = event in other.closes
                if other is message or message.sent is None or not (ends or not other.ended):
                    continue
                if other.sent > message.sent:
                    areas -= other.ugc
                elif ends and other.sent == message.sent and other.ugc & message.ugc:
                    issues.append(_equally_old(message))
            for other in by_reference.get(message.id, ()):
                if other is message or not _by_reference(other, message, event):
                    continue
                if message.sent is None or other.sent > message.sent:
                    areas -= other.ugc
                elif other.ended and other.sent == message.sent and other.ugc & message.ugc:
                    issues.append(_equally_old(message))
        areas = frozenset().union(*left.values())
        message.event_areas = {event: frozenset(a) for event, a in left.items() if event is not None and a}
        if areas or not message.ugc:
            live.append((message, areas))
    live.sort(key=lambda found: _order(found[0]))
    return live, [m for m in messages if m.evidence], sorted(set(issues))


def _equally_old(message):
    return f"{message.event} {message.key or message.id}: an equally old message ends the same area; the alert is kept"


def _by_reference(other, message, event):
    """May ``other``, which references ``message``, end or replace it for ``event`` (None: no VTEC identity)?

    Where both have VTEC, only for an event that both name.  A CAP cancellation needs nothing more: ending the messages
    it names is all it says.  Any other message must also be about the same kind of alert."""
    stated = other.events | other.closes
    if event is not None and stated and event not in stated:
        return False
    return other.cancel or other.event == message.event


# ---------------- COVERAGE ----------------

def monitored_areas(ugc, same, codes):
    """The configured area codes this alert covers.  A configured zone matches only when NWS names it; a configured
    county matches its own code, or a zone-based alert's SAME county code.  SAME codes belong to the whole message:
    after some of its zones were ended this can name a county too many, never one too few."""
    zone_states = {code[:2] for code in ugc if code[2] == "Z"}
    matched = []
    for code in codes:
        if code in ugc:
            matched.append(code)
            continue
        if nws_counties.is_forecast_zone(code):
            continue
        try:
            county = nws_counties.same_code(code)
        except nws_counties.CatalogueError:
            county = None
        if county in same and (not ugc or code[:2] in zone_states):
            matched.append(code)
    return sorted(matched)


def outside(ugc, same, codes):
    """Is this area provably none of the configured areas?  For what is left of a partly ended alert and for a
    record of an earlier answer; NWS itself selected every message of the current answer.

    A configured forecast zone is provably not covered only by an alert issued for zones (its list of zones is
    complete): no catalogue says which zones lie in a county, so a county-based warning may cover it."""
    if not ugc or not codes or monitored_areas(ugc, same, codes):
        return False
    by_county = any(code[2:3] == "C" for code in ugc)
    for code in codes:
        if nws_counties.is_forecast_zone(code):
            if by_county:
                return False
        else:
            try:
                if not nws_counties.same_code(code):
                    return False
            except nws_counties.CatalogueError:
                return False
    return True


# ---------------- SNAPSHOT RECORDS ----------------

SNAPSHOT_FILENAME = wx_alert_state.SOURCE_FILES["nws"]
#: The longest a record stays in effect after the last evidence of it (a complete answer listing it, or the newest
#: message about it).  NWS updates every alert well within this; past it the information is too old to repeat.
STALE_CEILING = timedelta(hours=24)


def previous_keys(entries):
    """``{message id: key}`` of the previous snapshot, for events without VTEC identity (an r0165 entry's key is its
    message id)."""
    keys = {}
    for entry in entries or ():
        key = str(entry.get("key") or "") if isinstance(entry, dict) else ""
        if not key or VTEC_KEY_RE.match(key):
            continue
        keys[key] = key
        for ident in entry.get("ids") or ():
            if isinstance(ident, str):
                keys[ident] = key
    return keys


def spoken_key(message, known=None):
    """The snapshot key: the VTEC event, or for a message without VTEC its own id -- except that an update keeps the
    key of the message it references, so an unchanged re-issue is not a new alert.  Two messages are never treated
    as one event because their sender, event name or text agree."""
    if message.key:
        return message.key
    for ident in [message.id, *sorted(message.references)]:
        if ident in (known or {}):
            return known[ident]
    return message.id or message.event


def group(live, known=None):
    """``[[(message, areas), ...], ...]``: the live messages of one event that say the same thing until the same time.
    Different text, different deadlines or different events are never merged."""
    groups = {}
    for message, areas in live:
        groups.setdefault((spoken_key(message, known), message.description or message.headline or "", message.expires,
                           message.ends), []).append((message, areas))
    return [sorted(members, key=lambda m: (m[0].id or "", m[0].sent_raw or "")) for members in groups.values()]


def validity(expires, ends, evidence_at):
    """``(detail_until, valid_until)`` as ISO text, or (None, None) when NWS gave no usable end."""
    expiry, end, seen = (wx_alert_state.parse_ts(v) for v in (expires, ends, evidence_at))
    event_end = end or expiry
    if event_end is None or seen is None:
        return None, None
    valid = min(event_end, seen + STALE_CEILING)
    detail = min(expiry, valid) if expiry else valid
    return wx_alert_state.format_ts(detail), wx_alert_state.format_ts(valid)


#: What belongs to one segment of an entry (see ``segment``).
SEGMENT_FIELDS = ("ids", "sent", "expires", "ends", "evidence_at", "detail_until", "valid_until", "ugc", "same",
                  "areas", "events")
#: What is composed for a whole entry (``entries(..., compose)``): never part of what joins segments.
COMPOSED_FIELDS = ("home", "text", "text_core", "headline", "reminder", "reminder_stale", "beep", "material")


def segment(members, codes, evidence_at, known=None, **fields):
    """One segment: a group of live messages of one event that say the same thing until the same time (``group``),
    flat, with ``fields`` (the wording and the station's policy).  ``entries`` joins segments into snapshot entries."""
    messages = [m for m, _areas in members]
    newest = max(messages, key=lambda m: (m.sent is not None, m.sent or 0, m.id or ""))
    ugc = sorted(set().union(*(areas for _m, areas in members)))
    same = sorted(set().union(*(m.same for m in messages)))
    detail_until, valid_until = validity(newest.expires, newest.ends, evidence_at)
    event_areas = {}
    for message in messages:
        for event, areas in message.event_areas.items():
            event_areas.setdefault(event, set()).update(areas)
    return {"key": spoken_key(newest, known), "event": newest.event, **fields,
            "ids": sorted({m.id for m in messages if m.id}), "sent": newest.sent_raw, "expires": newest.expires,
            "ends": newest.ends, "evidence_at": evidence_at, "detail_until": detail_until,
            "valid_until": valid_until, "ugc": ugc, "same": same, "areas": monitored_areas(ugc, same, codes),
            "events": {event: sorted(areas) for event, areas in sorted(event_areas.items())}}


def entries(segments, codes, compose=None):
    """Combine segments only when their wording, advertised end and reader deadlines agree.

    Every resulting entry can be expired independently by all consumers, even between polls.
    Each retains its segments for reconciliation. An r0165 entry stays as it is."""
    groups, legacy = {}, []
    for part in segments:
        if not is_record(part):
            legacy.append(part)
            continue
        wording = {k: v for k, v in part.items()
                   if k not in SEGMENT_FIELDS and k not in COMPOSED_FIELDS and k != "segments"}
        timing = (wx_alert_state.parse_ts(part.get("ends") or part.get("expires")),
                  wx_alert_state.parse_ts(part.get("detail_until")), wx_alert_state.parse_ts(part.get("valid_until")))
        group_key = (json.dumps(wording, sort_keys=True, default=str), timing)
        groups.setdefault(group_key, (wording, []))[1].append(part)
    result = []
    for wording, parts in groups.values():
        parts.sort(key=lambda p: (p["ids"], p.get("sent") or "", p["ugc"], p.get("expires") or ""))
        longest = max(parts, key=lambda p: (p["valid_until"] or "", p["detail_until"] or ""))
        areas = sorted({code for p in parts for code in p["areas"]})
        result.append({
            **wording,
            "ids": sorted({i for p in parts for i in p["ids"]}),
            "sent": max((p["sent"] for p in parts if p.get("sent")), default=None),
            "expires": longest["expires"], "ends": longest["ends"],
            "evidence_at": max(p["evidence_at"] for p in parts),
            "detail_until": max((p["detail_until"] for p in parts if p["detail_until"]), default=None),
            "valid_until": max((p["valid_until"] for p in parts if p["valid_until"]), default=None),
            "ugc": sorted({u for p in parts for u in p["ugc"]}),
            "same": sorted({c for p in parts for c in p["same"]}),
            "areas": areas, "home": bool(codes) and codes[0] in areas,
            "segments": [{k: p[k] for k in SEGMENT_FIELDS} for p in parts],
        })
        if compose is not None:
            result[-1].update(compose(result[-1]))
    return result + legacy


def _strings(value):
    return sorted({v for v in value if isinstance(v, str)}) if isinstance(value, list) else []


def segments_of(entry):
    """The flat segments of a snapshot entry (an r0165 entry, or a record without readable segments: itself)."""
    if not is_record(entry) or not isinstance(entry.get("segments"), list):
        return [entry] if isinstance(entry, dict) else []
    wording = {k: v for k, v in entry.items()
               if k not in SEGMENT_FIELDS and k not in COMPOSED_FIELDS and k != "segments"}
    parts = []
    for part in entry["segments"]:
        if not isinstance(part, dict):
            continue
        events = part.get("events") if isinstance(part.get("events"), dict) else {}
        parts.append({**wording, "ids": _strings(part.get("ids")), "sent": part.get("sent"),
                      "expires": part.get("expires"), "ends": part.get("ends"),
                      "evidence_at": part.get("evidence_at"), "detail_until": part.get("detail_until"),
                      "valid_until": part.get("valid_until"), "ugc": _strings(part.get("ugc")),
                      "same": _strings(part.get("same")), "areas": _strings(part.get("areas")),
                      "events": {e: _strings(a) for e, a in events.items() if isinstance(e, str)}})
    return parts


def is_record(entry):
    """A record written by this module (an r0165 entry has no explicit validity)."""
    return isinstance(entry, dict) and "valid_until" in entry and "detail_until" in entry


def until(entry, name):
    return wx_alert_state.parse_ts(entry.get(name)) if is_record(entry) else deadline_of(entry)


def in_effect(entry, now):
    """The event is in effect (r0165 entries: until their message expiry or end, whichever is earlier)."""
    deadline = until(entry, "valid_until")
    return deadline is not None and deadline > now


def detail_current(entry, now):
    deadline = until(entry, "detail_until")
    return deadline is not None and deadline > now


def merge_incomplete(previous, evidence, codes, now):
    """The segments of earlier entries that stay after an answer that can add and update alerts but proves nothing by
    leaving one out (the caller adds the answer's own).

    Each earlier segment in effect is kept, except in the areas where a message of this answer, at least as new as the
    record, ends or restates each of its events (by the rules of ``reconcile``); its own validity is unchanged.  A
    record that keeps several VTEC events in effect stays wherever one of them is left.  An r0165 entry (no areas) is
    replaced as a whole by any message about its event."""
    kept = []
    for entry in (part for item in previous for part in segments_of(item)):
        if not in_effect(entry, now):
            continue
        if not is_record(entry):
            key = str(entry.get("key") or "")
            if not any(_updates(m, entry, key if VTEC_KEY_RE.match(key) else None) for m in evidence):
                kept.append(entry)
            continue
        sent = wx_alert_state.parse_ts(entry.get("sent"))
        events = entry.get("events") if isinstance(entry.get("events"), dict) else {}
        left = {e: set(a) for e, a in events.items()} or {None: set(entry.get("ugc") or ())}
        for event, areas in left.items():
            for message in evidence:
                if (sent is not None and message.sent is not None and message.sent >= sent
                        and _updates(message, entry, event)):
                    areas -= message.ugc
        ugc = set().union(*left.values())
        if not ugc:
            continue
        if ugc != set(entry.get("ugc") or ()) or None not in left and any(
                set(a) != left[e] for e, a in events.items()):
            if outside(sorted(ugc), entry.get("same") or (), codes):
                continue
            entry = {**entry, "ugc": sorted(ugc), "areas": monitored_areas(ugc, entry.get("same") or (), codes)}
            if None not in left:
                entry["events"] = {e: sorted(a) for e, a in sorted(left.items()) if a}
        kept.append(entry)
    return kept


def _updates(message, entry, event):
    """May evidence ``message`` end or replace the earlier ``entry`` for its VTEC ``event`` (None: the entry has no VTEC
    event) in the message's areas?  As within one answer: by naming the event, when it ends it or itself keeps it in
    effect; or by referencing one of the entry's messages, when it is a cancellation or the same kind of alert and
    states no other VTEC events only (see _by_reference)."""
    stated = message.events | message.closes
    if event is not None and event in stated and (event in message.closes or not message.ended):
        return True
    ids = {i for i in entry.get("ids") or () if isinstance(i, str)} | {entry.get("key")}
    if not ids & (message.supersedes | {message.id}):
        return False
    if event is not None and stated and event not in stated:
        return False
    return message.cancel or message.event == entry.get("event")


def within(segments, codes, now):
    """The segments of earlier answers that are in effect and not provably outside the configured areas (an area
    removed by the operator ends its alerts at once, see ``outside``).  An r0165 entry has no areas and is kept until
    its own end."""
    kept = []
    for part in segments:
        if not isinstance(part, dict) or not in_effect(part, now):
            continue
        if is_record(part):
            if outside(part["ugc"], part["same"], codes):
                continue
            part = {**part, "areas": monitored_areas(part["ugc"], part["same"], codes)}
        kept.append(part)
    return kept


# ---------------- DERIVED OUTPUTS (beep, forecast and temperature wording) ----------------

def read_records(data_dir):
    """The snapshot's entries, or [] when there is no readable snapshot (nothing is known to be in effect)."""
    entries, status = wx_alert_state.read_snapshot(Path(data_dir) / SNAPSHOT_FILENAME)
    return [e for e in entries if isinstance(e, dict)] if status == wx_alert_state.OK else []


def beep_active(entries, now):
    return any(e.get("beep") is True and in_effect(e, now) for e in entries)


def outputs_enabled(config):
    """Whether the station's settings let NWS alerts be announced, reminded, beeped or worded.  Every reader asks
    this: the snapshot may have been written while they were on, and NWS may be unreachable since."""
    return config.get("nws_alerts_enabled") is not False and config.get("alerts_enabled") is not False


def beep_due(data_dir, now):
    """Is an alert whose type fires the beep in effect now?"""
    return beep_active(read_records(data_dir), now)


def current_headlines(entries, now):
    """The short lines a routine announcement may mention now, in snapshot order, each once: the current reminder
    of every record in effect (an r0165 entry: its headline)."""
    seen, result = set(), []
    for entry in entries:
        if not in_effect(entry, now):
            continue
        if is_record(entry):
            line = _text(entry.get("reminder") if detail_current(entry, now) else entry.get("reminder_stale"))
        else:
            line = _text(entry.get("headline"))
        if line and line not in seen:
            seen.add(line)
            result.append(line)
    return result


def active_lines(data_dir, now):
    """The reminder lines the temperature announcement may mention now."""
    return current_headlines(read_records(data_dir), now)


def active_headlines(data_dir, now):
    """The same, as the comma-separated text it has always parsed."""
    return ", ".join(active_lines(data_dir, now))


def effective_entries(entries, now):
    """Entries whose full description is current, in snapshot order; of NWS siblings with one text only the first (as
    the shared reader, wx_alert_state.effective_alerts).  The other stays in the snapshot with its own validity and
    speaks when the first has ended."""
    seen, result = {}, []
    for entry in entries or ():
        if not isinstance(entry, dict) or not _text(entry.get("text")):
            continue                                  # a type that is only mentioned or beeps has no description
        if not in_effect(entry, now) or not detail_current(entry, now):
            continue
        if wx_alert_state.nws_repeated_body(entry, seen):
            continue
        result.append(entry)
    return result


def _sync_directory(path):
    """Make the replacement itself survive a power failure, where the file system supports it."""
    try:
        descriptor = os.open(Path(path).parent, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(descriptor)
    except OSError:
        pass
    finally:
        os.close(descriptor)


# ---------------- ROUTINE AUDIO WITH ALERT WORDS (bounded invalidation) ----------------
#
# A routine Weather product (the temperature with its alert reminders, a forecast with the alert descriptions -- or,
# for an alert with no description of its own, its short reminder) is
# rendered on its own schedule -- a forecast only a few times a day -- and airs in rotation until the next render.
# Each records the alert lines it spoke; after every NWS poll, a product whose recorded lines are no longer what it
# would say now is rendered again at once (see update_local_wx_data._refresh_routine_products), so an ended,
# cancelled, expired or changed alert leaves rotation audio within one poll plus a render.  A product that spoke no
# alert is never re-rendered by this.

ALERT_WORDS_DIRNAME = "alert_words"
HEADLINES, DESCRIPTIONS = "headlines", "descriptions"
ROUTINE_SCRIPTS = ("current_temp.py", "wx_forecast.py")       # the only scripts a record may name


DESCRIPTION, REMINDER = "description", "reminder"


def forecast_lines(entries, now):
    """``[(DESCRIPTION | REMINDER, line)]`` in snapshot order: what a forecast says of the NWS alerts in effect now.
    This one selection renders the forecast and decides whether a recorded one is outdated.

    An alert whose full description is current is read by it (siblings with one text once; segments with their own
    openings), and never also by its reminder.  One with no description of its own -- its type is not announced, so
    only a short reminder was composed -- says that reminder, in the wording for what is current: its own, or, when
    the last NWS message has expired without a newer one, the stale-source wording.  A description that has lapsed
    falls back to the same wording when the type has a reminder, else is left out.  Each line once, so segments with
    other deadlines or areas (other wording) each keep theirs.  Only a record of this module has reminders; an older
    entry has none."""
    described = {id(entry) for entry in effective_entries(entries, now)}
    segments, spoken, result = set(), set(), []
    for entry in entries or ():
        if not isinstance(entry, dict):
            continue
        if id(entry) in described:                        # (effective_entries: in effect, description current)
            if _text(entry.get("text_core")):
                result.append((DESCRIPTION, wx_alert_state.nws_segment_text(entry["text_core"], entry.get("key"),
                                                                         segments)))
            continue
        if not in_effect(entry, now):
            continue
        current = detail_current(entry, now)
        if _text(entry.get("text")) and current:
            continue                                      # a sibling's text, read once, says it
        if not is_record(entry):
            continue
        line = _text(entry.get("reminder") if current else entry.get("reminder_stale"))
        if line and line not in spoken:
            spoken.add(line)
            result.append((REMINDER, line))
    return result


def routine_lines(kind, entries, now):
    """The alert lines a routine product of ``kind`` says now: the current reminders (temperature) or the text of
    every current description (forecast; its short reminders are ``routine_reminders``)."""
    if kind == HEADLINES:
        return current_headlines(entries, now)
    return [line for what, line in forecast_lines(entries, now) if what == DESCRIPTION]


def routine_reminders(entries, now):
    """The short reminders a forecast says now, for the alerts that have no description of their own."""
    return [line for what, line in forecast_lines(entries, now) if what == REMINDER]


def record_alert_words(data_dir, product, kind, lines, argv, *, amber=(), amber_until=None, reminders=()):
    """After ``product`` delivered audio containing ``lines`` (NWS descriptions or, for the temperature, reminders),
    ``reminders`` (a forecast's short reminders) and ``amber`` (AMBER-family), record them with the command that
    renders it again.  ``amber_until`` is when the first AMBER line expires, kept so that the
    audio is still found outdated once that passes and the snapshot cannot be read."""
    if kind not in (HEADLINES, DESCRIPTIONS) or not argv or argv[0] not in ROUTINE_SCRIPTS:
        raise ValueError(f"not a routine product: {product} {argv}")
    directory = Path(data_dir) / ALERT_WORDS_DIRNAME
    directory.mkdir(parents=True, exist_ok=True)
    wx_alert_state.write_state(directory / f"{product}.json",
                               {"product": product, "kind": kind, "lines": list(lines), "reminders": list(reminders),
                                "amber": list(amber),
                                "amber_until": (wx_alert_state.format_ts(amber_until)
                                                if amber and amber_until is not None else None),
                                "argv": list(argv)})


def forget_alert_words(data_dir, product):
    """``product`` was turned off: its last audio is no longer this station's concern, so it is not rendered again."""
    path = Path(data_dir) / ALERT_WORDS_DIRNAME / f"{product}.json"
    record, _error = wx_alert_state.read_state(path)
    if record and (record.get("lines") or record.get("reminders") or record.get("amber")):
        wx_alert_state.write_state(path, {**record, "lines": [], "reminders": [], "amber": [], "amber_until": None})


def _amber_outdated(record, spoken, enabled, snapshot, status, now):
    """Whether recorded AMBER wording must go: its source is switched off, the snapshot now says something else, or
    -- when the snapshot cannot be read -- the recorded expiry has passed.  An unreadable snapshot alone proves
    nothing."""
    if not enabled:
        return True
    if status == wx_alert_state.OK:
        return spoken != wx_alert_state.amber_forecast_lines(snapshot, now)
    until = wx_alert_state.parse_ts(record.get("amber_until"))
    return until is not None and until <= now


def stale_routine_products(data_dir, now, *, nws_enabled=True, amber_enabled=True):
    """``[(product, argv)]``: products whose delivered audio speaks NWS or AMBER lines that are no longer current,
    including any from a source the station has since switched off.  Audio that spoke no alert of a source is not
    rendered again for that source."""
    directory = Path(data_dir) / ALERT_WORDS_DIRNAME
    if not directory.is_dir():
        return []
    entries, stale = read_records(data_dir), []
    amber, amber_status = wx_alert_state.read_snapshot(
        Path(data_dir) / wx_alert_state.SOURCE_FILES["amber"], "amber")
    for path in sorted(directory.glob("*.json")):
        record, _error = wx_alert_state.read_state(path)
        if not record or record.get("kind") not in (HEADLINES, DESCRIPTIONS):
            continue
        lines, spoken_amber = record.get("lines"), record.get("amber")
        reminders = record.get("reminders") if isinstance(record.get("reminders"), list) else []   # an older record has none
        if not lines and not reminders and not spoken_amber:
            continue
        argv = record.get("argv")
        if not isinstance(argv, list) or not argv or argv[0] not in ROUTINE_SCRIPTS or not all(
                isinstance(a, str) for a in argv):
            continue
        # A description (or a temperature reminder) is outdated when what is current differs.  A forecast's short
        # reminder is outdated when it is no longer current; a newly current one waits for the product's next
        # scheduled or manual render rather than rendering a forecast for each incoming advisory.
        if ((lines and lines != (routine_lines(record["kind"], entries, now) if nws_enabled else []))
                or (reminders and not set(reminders) <= set(routine_reminders(entries, now) if nws_enabled else ()))
                or (spoken_amber and _amber_outdated(record, spoken_amber, amber_enabled, amber, amber_status, now))):
            stale.append((str(record.get("product") or path.stem), argv))
    return stale


def write_snapshot(path, entries, write):
    """Replace the snapshot atomically (``write`` raises on failure, leaving the previous one in place)."""
    write(path, entries)
    _sync_directory(path)
