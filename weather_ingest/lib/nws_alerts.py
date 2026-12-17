"""NWS active alerts: retrieval, validation, reconciliation and expiry-aware derived outputs.

Used by update_local_wx_data.py (the poller) and, for the derived outputs, by wx_alert_beep.py, wx_forecast.py and
current_temp.py.  No Django, no module-level configuration and no side effects on import.  Rules and their reasons:
docs/WEATHER_ALERT_COMBINED.md, "Multi-county NWS alerts".

Vocabulary:

* message  -- one NWS CAP message, identified by its CAP id.
* event    -- one NWS event, identified by its VTEC office.phenomenon.significance.number (the snapshot "key") and the
  year NWS issued it in, because the numbers start again every January.
* segment  -- one live message of an event.  NWS often describes one event with several live messages that cover
  different areas with different details, so an event is never reduced to a single message.
* complete -- the answer was fully understood, so an alert that is absent from it is over.
* evidence -- a message whose CAP fields are all valid.  Only evidence can replace or cancel another message, only in
  the areas (UGC codes, as NWS issued them) both messages name, and only for the events that its valid VTEC elements
  or its explicit references name.
* history  -- the evidence of earlier answers, so an older message cannot bring back what a newer one ended, whatever
  the later answers contain.
* state    -- everything one answer led to: the spoken entries, the beep and headline records, and the history.  It
  becomes valid as a whole, see "STATE".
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
    elements: tuple = ()              # its valid VTEC elements; identify() turns them into events and closes
    first_reference: datetime | None = None   # the oldest sent time among its references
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
    text: str | None = None
    text_core: str | None = None
    props: dict | None = None         # None for an entry carried from the previous snapshot
    matched_before: bool = False      # carried: it covered a monitored county when it was stored
    content: str | None = None        # digest of its content, for telling versions of one id apart
    from_history: bool = False        # an earlier message: never announced, only what it ended counts
    over: bool = False                # from the history: its own end has passed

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

    references, sent_references, raw_references = set(), [], p.get("references")
    if raw_references is not None and not isinstance(raw_references, list):
        issues.append("unreadable references")
        raw_references = []
    for reference in raw_references or []:
        target = _text(reference.get("identifier")) if isinstance(reference, dict) else None
        if target is None:
            issues.append("unreadable references")
        else:
            references.add(target)
            sent_references.append(wx_alert_state.parse_ts(reference.get("sent")))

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
        id=ident, event=event, key=key, elements=tuple(sorted(vtec.elements)), sent=sent,
        first_reference=min((r for r in sent_references if r), default=None), sent_raw=sent_raw, expires=times["expires"], ends=times["ends"], ugc=ugc, same=same,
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
        by_id.setdefault(message.id, {}).setdefault(message.content, message)
    for ident, versions in by_id.items():
        unique.extend(versions.values())
        if len(versions) > 1:
            issues.append(f"message {ident} was received with {len(versions)} different contents")
            for message in versions.values():
                message.evidence = False
    return unique, issues


# ---------------- IDENTITY ----------------
#
# A CAP id names one message and its content.  A VTEC key names one event only within the year NWS issued it in, and an
# event can last into the next year under its old number.  Every rule below therefore compares the key *and* that year.

def identify(messages):
    """Set ``events`` and ``closes`` of all messages: the key and year of every event they declare in effect or end.

    Oldest first, so each message can be tied to the event that an earlier one established.  An ending whose event
    cannot be determined ends nothing; a live message then is an event of its own."""
    known = {}
    for message in sorted(messages, key=lambda m: (m.sent is not None, m.sent, m.id or "") if m.sent else (False,)):
        years = {element: _issue_year(message, element, known.get(element[1], ())) for element in message.elements}
        message.events = frozenset(f"{e[1]}.{year or '?' + str(message.id)}" for e, year in years.items()
                                   if e[0] not in _ENDED_ACTIONS)
        # One message that both ends and continues an event: it stays in effect.
        message.closes = frozenset(f"{e[1]}.{year}" for e, year in years.items()
                                   if e[0] in _ENDED_ACTIONS and year) - message.events
        if message.evidence:
            for (_action, key, _begin, end), year in years.items():
                if year:
                    known.setdefault(key, []).append((year, message.id, end))


def _issue_year(message, element, known):
    """The year (UTC) NWS issued this event in, or None.  ``known``: (year, message id, end) of earlier messages."""
    action, _key, begin, end = element
    if message.sent is None:
        return None
    sent = message.sent.astimezone(timezone.utc)
    if action == "NEW":
        return sent.year
    linked = {year for year, ident, _end in known if ident in message.references}
    if len(linked) == 1:
        return linked.pop()
    # The event is at least as old as its begin and as the oldest message this one refers to.
    earliest = min((t.astimezone(timezone.utc) for t in (message.first_reference, _utc(begin)) if t), default=sent)
    if earliest.year < sent.year:
        return earliest.year
    if _utc(end) and _utc(end).year < sent.year:
        return _utc(end).year
    # The same number can belong to an event of the old year: usually in January, for a river flood much later.  Only
    # EXT and EXB change an event's end (NWSI 10-1703, 2.1.2), so any other action must state the end already known.
    same_end = {year for year, _ident, known_end in known if known_end == end}
    if len(same_end) == 1:
        return same_end.pop()
    years = {year for year, _ident, _end in known}
    if action in ("EXT", "EXB") and len(years) == 1:
        return years.pop()
    return sent.year if sent.month > 1 or (message.first_reference and not known) else None


def check_age(messages, now):
    """Issues.  Withdraw what the history cannot judge: a message older than the history reaches back is not used at all
    (NWS messages expire within about 30 hours), and one from the future ends nothing."""
    issues = []
    for message in messages:
        if message.sent is None:
            continue
        if message.sent > now + _CLOCK_TOLERANCE:
            message.evidence = False
        elif message.sent <= now - HISTORY_RETENTION:
            if not message.ended and (message.deadline is None or message.deadline > now):
                issues.append(f"{message.event} {message.key or message.id}: sent more than "
                              f"{HISTORY_RETENTION.days} days ago; not used")
            message.evidence, message.ended = False, message.ended or "outdated"
    return issues


def check_repeats(messages, records):
    """Issues.  A CAP id that was received earlier with other content: the first version counts, the new one is no
    evidence."""
    known, issues = {r["id"]: r["content"] for r in records}, []
    for message in messages:
        if known.get(message.id, message.content) != message.content:
            message.evidence = False
            issues.append(f"message {message.id} was received earlier with different content")
    return issues


# ---------------- RECONCILIATION ----------------

def reconcile(messages):
    """``(live, issues)``: ``live`` is ``[(message, areas)]`` for every message that still says something.

    A message loses an area only to evidence that names the same area code, is newer, and speaks about the same event
    -- by ending it or by restating it -- or references the message (see _by_reference).  Areas are compared as NWS
    issued them, never per county: a county can contain several forecast zones, and cancelling one of them leaves the
    rest of the county under the warning.  A message about several events keeps an area while one of them is still in
    effect there.  Whatever cannot be decided keeps the alert.

    A message from the history counts only where what it said has ended since: until then its own alert is among the
    messages, and an older version must stay usable if NWS lists only that."""
    messages, issues = merge_repeats(messages)
    identify(messages)
    by_event, by_reference = {}, {}
    for message in messages:
        if message.evidence:
            for event in message.events | message.closes:
                by_event.setdefault(event, []).append(message)
            for ident in message.supersedes:
                by_reference.setdefault(ident, []).append(message)
    live, over = [], {}
    earliest = datetime.min.replace(tzinfo=timezone.utc)
    for message in sorted(messages, key=lambda m: m.sent or earliest, reverse=True):
        if message.ended or message.over:
            over[id(message)] = message.ugc
            continue
        left = {event: set(message.ugc) for event in message.events or (None,)}
        for event, areas in left.items():
            for other in by_event.get(event, ()):
                ends = event in other.closes
                if other is message or message.sent is None or not (ends or not other.ended):
                    continue
                if other.sent > message.sent:
                    areas -= other.ugc if ends or not other.from_history else over[id(other)]
                elif ends and other.sent == message.sent and not other.from_history and other.ugc & message.ugc:
                    issues.append(_equally_old(message))
            for other in by_reference.get(message.id, ()):
                if other is message or not _by_reference(other, message, event):
                    continue
                if message.sent is None or other.sent > message.sent:
                    areas -= over[id(other)] if other.from_history else other.ugc
                elif other.ended and other.sent == message.sent and not other.from_history and other.ugc & message.ugc:
                    issues.append(_equally_old(message))
        areas = frozenset().union(*left.values())
        over[id(message)] = message.ugc - areas
        if not message.from_history and (areas or not message.ugc):
            live.append((message, areas))
    live.sort(key=lambda found: _order(found[0]))
    return live, sorted(set(issues))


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


# ---------------- HISTORY ----------------

#: How long a message is remembered after it was sent, and how old a message may be to be used at all.  The two must be
#: equal: then no message can be eligible after the evidence against it was dropped.
HISTORY_RETENTION = timedelta(days=7)
_CLOCK_TOLERANCE = timedelta(hours=1)
_ACTIONS = frozenset("NEW CON EXT EXA EXB UPG CAN EXP COR".split())


def history_record(message):
    return {"id": message.id, "content": message.content, "event": message.event, "sent": message.sent_raw,
            "expires": message.expires, "ends": message.ends, "ended": bool(message.ended), "cancel": message.cancel,
            "vtec": [list(e) for e in message.elements], "ugc": sorted(message.ugc),
            "references": sorted(message.references), "supersedes": sorted(message.supersedes),
            "first_reference": message.first_reference and message.first_reference.isoformat()}


def history_message(record, now):
    """A stored record as a message, or None when it is unusable or outdated."""
    try:
        texts = {}
        for name in ("ugc", "references", "supersedes"):
            if not isinstance(record[name], list) or not all(isinstance(v, str) and v for v in record[name]):
                return None
            texts[name] = frozenset(record[name])
        elements = tuple(tuple(e) for e in record["vtec"])
        if not all(len(e) == 4 and e[0] in _ACTIONS and VTEC_KEY_RE.match(e[1]) and _vtec_time(e[2])
                   and _vtec_time(e[3]) for e in elements):
            return None
        sent, deadline = wx_alert_state.parse_ts(record["sent"]), deadline_of(record)
        if not (sent and deadline and _text(record["id"]) and _text(record["event"]) and _text(record["content"])
                and texts["ugc"] and all(isinstance(record[name], bool) for name in ("ended", "cancel"))
                and (record["first_reference"] is None or wx_alert_state.parse_ts(record["first_reference"]))):
            return None
    except (KeyError, TypeError, ValueError, AttributeError):
        return None
    if not now - HISTORY_RETENTION < sent <= now + _CLOCK_TOLERANCE:
        return None
    return Message(id=record["id"], event=record["event"], elements=elements, sent=sent, sent_raw=record["sent"],
                   expires=record["expires"], ends=record["ends"], **texts, cancel=record["cancel"],
                   first_reference=wx_alert_state.parse_ts(record["first_reference"]), evidence=True, from_history=True,
                   content=record["content"], ended="ended" if record["ended"] else None, over=deadline <= now)


def update_history(records, messages, now):
    """The records to keep after an answer.  The first version of a message stays; nothing is ever replaced."""
    kept = {r["id"]: r for r in records if history_message(r, now) is not None}
    for message in messages:
        if message.evidence and message.props is not None:
            kept.setdefault(message.id, history_record(message))
    return sorted(kept.values(), key=lambda r: (wx_alert_state.parse_ts(r["sent"]), r["id"]))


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
                     "counties": monitored_counties(areas, m.same, codes), "expires": m.expires, "ends": m.ends}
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


def without_ended(entries, now):
    """The entries with every one that has ended replaced by what it absorbed and is still in effect, or None when
    there is nothing to replace."""
    if not any(not in_effect(e, now) and effective_entries([e], now) for e in entries or ()):
        return None
    return [{k: v for k, v in e.items() if k != "absorbed"} for e in all_entries(entries) if in_effect(e, now)]


def alert_record(message, areas, codes, **extra):
    """One alert in effect, as the state keeps it: for the beep and the wording, and to carry it into later answers."""
    return {"id": message.id, "event": message.event, "key": message.key or message.id, "sent": message.sent_raw,
            "expires": message.expires, "ends": message.ends, "ugc": sorted(areas), "same": list(message.same),
            "counties": monitored_counties(areas, message.same, codes), "content": message.content,
            "text": message.text, "text_core": message.text_core, "headline_raw": message.headline, **extra}


def carried_messages(state, now):
    """The previous unexpired alerts as messages, for an answer that cannot prove they are over.

    Without a usable state only the snapshot is left.  Its entries have no verified content, so they end nothing, and
    those written by r0165 have no area or message identity either: only an equal current text can replace them;
    otherwise they stay until their own end or the next complete answer."""
    records = {r["id"]: r for r in state["messages"] if history_message(r, now) is not None}
    alerts = state["alerts"]
    if alerts is None:
        alerts = []
        for entry in all_entries(state["entries"]):
            key = str(entry.get("key") or "")
            legacy = [{"id": None if VTEC_KEY_RE.match(key) else key or None, "expires": entry.get("expires"),
                       "ends": entry.get("ends")}]
            alerts += [{**segment, **{name: entry.get(name) for name in ("event", "key", "text", "text_core")}}
                       for segment in _segments(entry) or legacy if _text(entry.get("text"))]
    return [_carried(alert, records.get(alert.get("id")), now) for alert in alerts if in_effect(alert, now)]


def _carried(alert, record, now):
    def codes(name):
        value = alert.get(name)
        return sorted({c for c in value if isinstance(c, str)}) if isinstance(value, list) else []
    key = alert["key"] if isinstance(alert.get("key"), str) and VTEC_KEY_RE.match(alert["key"]) else None
    sent_raw = alert.get("sent") if isinstance(alert.get("sent"), str) else None
    end = wx_alert_state.parse_ts(alert.get("ends"))
    message = Message(
        id=_text(alert.get("id")), event=str(alert.get("event") or ""), key=key, sent_raw=sent_raw,
        sent=wx_alert_state.parse_ts(sent_raw), expires=alert.get("expires"), ends=alert.get("ends"),
        ugc=frozenset(codes("ugc")), same=tuple(codes("same")), headline=alert.get("headline_raw"),
        text=_text(alert.get("text")), text_core=alert.get("text_core"), content=alert.get("content"),
        matched_before=bool(codes("counties")),
        elements=(("CON", key, None, f"{end.astimezone(timezone.utc):%y%m%dT%H%MZ}" if end else _VTEC_OPEN_TIME),) if key else ())
    if record is not None and record["content"] == message.content:
        verified = history_message(record, now)
        message.evidence = True
        for name in ("elements", "references", "supersedes", "first_reference"):
            setattr(message, name, getattr(verified, name))
    return message


def merge_carried(messages, carried):
    """Current messages plus every carried one the answer does not itself contain in usable form."""
    current = {m.id for m in messages if m.evidence and not m.damaged}
    texts = {(m.key, m.text) for m in messages if m.text and not m.ended}
    return messages + [c for c in carried if not (c.id and c.id in current)
                       and not (not c.ugc and c.text and (c.key, c.text) in texts)]


# ---------------- STATE ----------------
#
# STATE_FILENAME holds everything an answer led to; the snapshot is the part of it that the coordinator, the engine and
# the forecast read.  Two files cannot be replaced at once, so a revision of the state names the checksum of its
# snapshot and is valid only while exactly that snapshot is in place.  Publishing writes the state first, with the new
# and the still valid revision, and then replaces the snapshot.  That replacement is the one moment at which the
# announcement, the beep, the wording and the history change, for every reader.  Interrupted before it, everything is
# still the old revision, and the next poll finishes the prepared one, also when NWS cannot be reached.

STATE_FILENAME, SNAPSHOT_FILENAME = "nws_alert_state.json", wx_alert_state.SOURCE_FILES["nws"]
#: After this long without an answer, an ending may have been missed: see "Cold start" in the documentation.
CONTINUITY = timedelta(hours=1)


def encode(value):
    """Exactly the bytes that the poller writes for ``value``."""
    return json.dumps(value, separators=(",", ":")).encode("utf-8")


def checksum(raw):
    """Identity of a snapshot file; None stands for "there is none"."""
    return None if raw is None else hashlib.sha256(raw).hexdigest()


def read_bytes(path):
    try:
        return Path(path).read_bytes()
    except OSError:
        return None


def read_revisions(path):
    """``(revisions, problem)``, newest first.  A missing file is no problem: nothing was published yet."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return [], None
    except (OSError, ValueError, RecursionError) as exc:
        return [], f"{type(exc).__name__}: {exc}"
    revisions = data.get("revisions") if isinstance(data, dict) and data.get("schema") == 1 else None
    if not isinstance(revisions, list) or not revisions or not all(_usable(r) for r in revisions):
        return [], "not an NWS alert state"
    return revisions, None


def _usable(revision):
    return (isinstance(revision, dict) and {"snapshot", "entries", "unverified_since", "answered_at"} <= set(revision)
            and all(isinstance(revision.get(name), list) for name in ("messages", "alerts"))
            and all(isinstance(a, dict) and {"id", "key"} <= set(a) and isinstance(a.get("event"), str)
                    for a in revision["alerts"])
            and (revision["entries"] is None or isinstance(revision["entries"], list)))


def revision_in_place(revisions, raw):
    """The revision that belongs to the snapshot content ``raw``, or None."""
    return next((r for r in revisions if r["snapshot"] == checksum(raw)), None)


def current_alerts(data_dir):
    """The alert records that belong to the snapshot in place, or None when there is no such state."""
    raw = read_bytes(Path(data_dir) / SNAPSHOT_FILENAME)          # first: a newer state still names this snapshot
    revision = revision_in_place(read_revisions(Path(data_dir) / STATE_FILENAME)[0], raw)
    return None if revision is None else revision["alerts"]


class StateNotStored(Exception):
    """The state file could not be written; the snapshot was not touched."""


def interrupted(snapshot_path, state_path):
    """Is there a prepared revision whose snapshot is not in place yet?"""
    revisions, _problem = read_revisions(state_path)
    return bool(revisions) and revisions[0]["snapshot"] != checksum(read_bytes(snapshot_path))


def publish(snapshot_path, state_path, state, write, *, answered=True):
    """Make ``state`` the valid one.  ``write(path, value)`` replaces a file atomically or raises; after an exception
    the previous revision is still valid.  ``answered`` False: nothing new came from NWS, so the snapshot keeps its
    time, which is how Weather Health dates the last answer."""
    entries, before = state["entries"], read_bytes(snapshot_path)
    state = {**state, "snapshot": None if entries is None else checksum(encode(entries))}
    valid = revision_in_place(read_revisions(state_path)[0], before)
    keep = [valid] if valid is not None and valid["snapshot"] != state["snapshot"] else []
    try:
        write(state_path, {"schema": 1, "revisions": [state, *keep]})
    except Exception as exc:
        raise StateNotStored(f"{type(exc).__name__}: {exc}") from exc
    _sync_directory(state_path)
    if entries is not None and (answered or state["snapshot"] != checksum(before)):
        try:
            write_snapshot(snapshot_path, state, write, answered=answered)
        except Exception as exc:
            raise OSError(f"snapshot publication failed (Error writing {snapshot_path}: {exc})") from exc
    return state


def write_snapshot(path, state, write, *, answered):
    write(path, state["entries"])
    _sync_directory(path)
    at = wx_alert_state.parse_ts(state["answered_at"])
    if not answered and at is not None:
        os.utime(path, (at.timestamp(), at.timestamp()))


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


# ---------------- DERIVED OUTPUTS (beep, forecast and temperature wording) ----------------

#: The plain alert.txt/warn.txt markers carry no expiry.  They are used only while there is no valid state (until the
#: first poll after an upgrade), and only while this fresh, so they can never outlive an outage.
LEGACY_MARKER_FRESH_SECONDS = 15 * 60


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
    alerts = current_alerts(data_dir)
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
    alerts = current_alerts(data_dir)
    return beep_active(alerts, now) if alerts is not None else legacy_marker_current(legacy_path, now)
