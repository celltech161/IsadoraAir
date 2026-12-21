"""What the spoken Weather/AMBER announcement must say now: one decision, shared by the coordinator that makes it
and by Weather Health, which only reports on it.

Pure Python and read-only, like ``wx_alert_state`` (which it builds on).  ``weather_ingest/wx_alert.py`` (the one
producer of ``WxAlert/wx_alert.flac``) calls ``desired_items``/``compose`` to decide what to render; Weather Health
calls ``assess`` to ask *whether an announcement is required at all* and, if so, whether it has been published.  An
alert being active is not that: an advisory that is reminder-only, an alert already read, a baseline alert and a timed
reminder that is not yet due all need no announcement, and no ``wx_alert.flac`` is expected for them.

Nothing here writes, renders, publishes, nudges the engine or marks anything delivered.  The audio engine does not
import this module.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from isadoraair import wx_alert_state as ws

#: The timed reminder interval when the setting is not a positive whole number of minutes.
DEFAULT_TIMED_INTERVAL = timedelta(minutes=30)

#: How long an announcement that has become due may take to appear, measured from when it became due (the coordinator
#: records the first pass that found it required, ``required_since``; see ``_anchor``), as set by the code that makes
#: it: the pollers run every 5 minutes (``update_local_wx_data.py``, the cron cadence its comments and the production
#: journals show), the coordinator they run is stopped after ``COORDINATOR_TIMEOUT_SECONDS`` (330) and a cycle still
#: running makes the next one skip.  Within one cycle plus one coordinator run a missing generation is normal; past it
#: the cycle that should have produced it has ended without doing so.  A test pins both numbers to their source.
POLL_CADENCE_SECONDS = 300
COORDINATOR_TIMEOUT_SECONDS = 330
GENERATION_GRACE = timedelta(seconds=POLL_CADENCE_SECONDS + COORDINATOR_TIMEOUT_SECONDS)


def timed_interval(enabled, minutes):
    """The timed reminder interval, or None while timed reminders are off (the coordinator's own rule)."""
    if not enabled:
        return None
    return timedelta(minutes=minutes if type(minutes) is int and minutes > 0 else 30)


# ---------------- what to say (the coordinator's decision) ----------------

def announced(state):
    value = (state or {}).get("announced")
    return {k: [r for r in v if isinstance(r, dict)] for k, v in value.items()
            if isinstance(k, str) and isinstance(v, list)} if isinstance(value, dict) else {}


def pending(state):
    return bool(state and state.get("active") and not state.get("delivered_at"))


def item(alert, kind):
    deadline = ws.item_deadline(alert, kind)
    return {**ws.item(alert, kind), "event": alert["event"],
            "material": alert["material"] if kind == ws.FULL else None,
            "until": ws.format_ts(alert["until"]), "deadline": ws.format_ts(deadline)}


def desired_items(state, alerts, now, interval_for):
    """What the announcement should say now ([] = nothing to air).  ``interval_for()`` returns the timed reminder
    interval or None; it is asked only when it matters, as the coordinator always did."""
    said = announced(state)
    new = [i for i, a in enumerate(alerts) if a["text"] and not ws.covered(a, said)]
    if new:
        # What is new first (in priority order), then the alerts already read, by their reminders.
        return ([item(alerts[i], ws.FULL) for i in new]
                + [item(a, ws.REMINDER) for i, a in enumerate(alerts)
                   if i not in new and a["source"] == "nws" and a["reminder"]])
    reminders = [item(a, ws.REMINDER) for a in alerts if a["source"] == "nws" and a["reminder"]]
    if not reminders:
        return []
    interval = interval_for()
    if interval is None:
        return []
    if pending(state) and all(i.get("kind") == ws.REMINDER for i in state.get("items") or ()):
        return reminders                       # a reminder that has not aired yet stays due
    last = ws.parse_ts((state or {}).get("last_delivered_at"))
    if pending(state) or (last is not None and now < last + interval):
        return []
    return reminders


def retained(state, sources, now):
    """The pending announcement's items from a source that cannot be read now: kept, each until its own deadline,
    rather than dropped for want of a file."""
    if not pending(state):
        return []
    unknown = ws.unknown_sources(sources)
    return [i for i in state.get("items") or () if isinstance(i, dict) and i.get("source") in unknown
            and (ws.parse_ts(i.get("deadline")) or now) > now]


def compose(state, alerts, sources, now, interval_for):
    """``desired_items`` from what is known, with the retained items in their places: descriptions first (NWS before
    AMBER), then reminders."""
    items = desired_items(state, alerts, now, interval_for)
    kept = retained(state, sources, now)
    if not kept:
        return items
    merged = items + kept
    order = ws.SOURCE_ORDER.index
    return (sorted((i for i in merged if i["kind"] == ws.FULL), key=lambda i: order(i["source"]))
            + [i for i in merged if i["kind"] != ws.FULL])


# ---------------- the baseline policy (first run, and a source's first readable pass) ----------------

def with_announced(announced, alerts):
    """``announced`` with every current full description recorded as read."""
    for alert in alerts:
        if alert["text"] and not ws.covered(alert, announced):
            announced.setdefault(ws.alert_id(alert), []).append(
                {"material": alert["material"], "until": ws.format_ts(alert["until"])})
    return announced


def finish_baseline(state, alerts, sources):
    """``(announced, still_waiting, arrived)``: a source that could not be read at the first run (``awaiting_baseline``)
    is taken as already read the first time it can be, as the other was.  The coordinator records the result; Weather
    Health applies it to what it assesses, so both judge the same alerts as already announced."""
    waiting = list((state or {}).get("awaiting_baseline") or [])
    unknown = ws.unknown_sources(sources)
    arrived = [source for source in waiting if source not in unknown]
    if not arrived:
        return announced(state), waiting, []
    return (with_announced(announced(state), [a for a in alerts if a["source"] in arrived]),
            [source for source in waiting if source not in arrived], arrived)


# ---------------- whether an announcement is required (Weather Health) ----------------

NO_ALERTS = "no_alerts"            # nothing is in effect
NONE_REQUIRED = "none_required"    # alerts are in effect, none needs an announcement now
REQUIRED = "required"              # an announcement is due (published or not: see ``published``)
UNKNOWN = "unknown"                # what is in effect cannot be established

#: ``reasons`` of NONE_REQUIRED, and what each means.
REASON_REMINDER_ONLY = "reminder_only"            # carried by the routine weather announcements, not by WxAlert
REASON_ALREADY_ANNOUNCED = "already_announced"    # its current description has aired
REASON_BASELINE = "baseline"                      # recorded as already announced at first run or upgrade
REASON_TIMED_OFF = "timed_reminders_off"
REASON_TIMED_NOT_DUE = "timed_reminder_not_due"
REASON_BASELINE_PENDING = "baseline_pending"      # no record yet: the next coordinator pass records them as announced


@dataclass(frozen=True)
class Assessment:
    verdict: str
    reasons: tuple = ()
    items: tuple = ()                  # REQUIRED: what must be said
    recorded: bool = False             # REQUIRED: the coordinator's record of a published generation says exactly this
    published: bool = False            # REQUIRED: ... and the audio file it describes is in place, unchanged
    due_at: datetime | None = None     # REQUIRED and not published: when it became due, if the evidence says
    due_how: str | None = None         # ... and by what evidence: observed / due / polled
    last_error: str | None = None      # the coordinator's own record of a failed pass
    coordination: dict | None = None   # the poller's record that the coordinator's newest run failed (see wx_alert_coordination)
    unknown: tuple = ()                # sources whose content cannot be established
    detail: str = ""


def _anchor(items, state, now, interval_for, polled):
    """``(when, how)``: when the required announcement became due, from evidence that no later poll can extend.

    * ``observed``: the coordinator recorded ``required_since`` the first time a pass found something required and not
      published, and keeps it until a generation is published or nothing is required (it survives any number of polls,
      retries and changes of content in between).  It is the one evidence that holds for AMBER (its feed carries no
      issue time) and for an alert NWS issued long before this station found it.
    * ``due``: a timed reminder, from the end of its interval, before a pass has recorded it.
    * ``polled``: no pass has recorded it yet; the newest poll that could have brought it.  A coordinator that cannot
      even write its first record is reported by its recorded error where it records one.
    Otherwise ``(None, None)``: no evidence, no allowance."""
    since = ws.parse_ts((state or {}).get("required_since"))
    if since is not None:
        return min(since, now), "observed"
    if all(entry.get("kind") == ws.REMINDER for entry in items):
        interval = interval_for()
        last = ws.parse_ts((state or {}).get("last_delivered_at"))
        if interval is not None and last is not None:
            return min(last + interval, now), "due"
    moments = [polled[source] for source in {entry.get("source") for entry in items} if polled.get(source)]
    if moments:
        return min(max(moments), now), "polled"
    return None, None


def assess(state, state_error, alerts, sources, now, interval_for, audio=None, polled=None, coordination=None):
    """Is an announcement required now, and has it been published?  ``state``/``state_error`` from
    ``wx_alert_state.read_state(path, accept_legacy=True)``; ``alerts``/``sources`` from
    ``wx_alert_state.effective_alerts`` (None alerts: no source is known); ``audio`` the published file's
    ``audio_identity`` (or None); ``polled`` maps a source to when its snapshot was last committed; ``coordination`` is
    ``wx_alert_coordination.failure`` (the newest run of the coordinator, by either poller, failed) or None.  Read-only."""
    polled = polled or {}
    unknown = tuple(sorted(ws.unknown_sources(sources)))
    if state_error not in (None, "missing", "legacy"):
        return Assessment(UNKNOWN, ("coordinator_record_unreadable",), unknown=unknown,
                          detail=f"The alert coordinator's record cannot be read ({state_error}).")
    if alerts is None:
        return Assessment(UNKNOWN, ("no_source_known",), unknown=unknown)
    last_error = (state or {}).get("last_error") if state_error is None else None

    if state_error in ("missing", "legacy"):
        # The coordinator records whatever is in effect at its next pass as already announced (first run, upgrade).
        if unknown:
            return Assessment(UNKNOWN, ("source_unknown",), unknown=unknown)
        if not alerts:
            return Assessment(NO_ALERTS)
        return Assessment(NONE_REQUIRED, (REASON_BASELINE_PENDING,))

    # The coordinator's pass takes the alerts of a source that has just become readable as already announced before it
    # decides; so does this assessment.
    if state.get("awaiting_baseline"):
        said, waiting, _arrived = finish_baseline(state, alerts, sources)
        state = {**state, "announced": said, "awaiting_baseline": waiting}
    items = compose(state, alerts, sources, now, interval_for)
    if items:
        fingerprint = ws.content_fingerprint(items)
        expected = state.get("audio") or {}
        recorded = bool(pending(state) and state.get("fingerprint") == fingerprint)
        published = bool(recorded and audio is not None
                         and (audio.get("size"), audio.get("mtime_ns")) == (expected.get("size"), expected.get("mtime_ns")))
        due, how = (None, None) if recorded else _anchor(items, state, now, interval_for, polled)
        return Assessment(REQUIRED, items=tuple(items), recorded=recorded, published=published, due_at=due,
                          due_how=how, last_error=last_error, coordination=coordination, unknown=unknown)

    if unknown:
        return Assessment(UNKNOWN, ("source_unknown",), unknown=unknown, last_error=last_error)
    if not alerts:
        return Assessment(NO_ALERTS, last_error=last_error)

    said, reasons = announced(state), []
    if any(a["text"] and ws.covered(a, said) for a in alerts):
        reasons.append(REASON_BASELINE if (state or {}).get("baseline") else REASON_ALREADY_ANNOUNCED)
    if any(not a["text"] and a["source"] == "nws" and a["reminder"] for a in alerts):
        reasons.append(REASON_REMINDER_ONLY)
        interval = interval_for()
        if interval is None:
            reasons.append(REASON_TIMED_OFF)
        else:
            reasons.append(REASON_TIMED_NOT_DUE)
    elif any(a["source"] == "nws" and a["reminder"] for a in alerts):
        interval = interval_for()
        reasons.append(REASON_TIMED_OFF if interval is None else REASON_TIMED_NOT_DUE)
    return Assessment(NONE_REQUIRED, tuple(dict.fromkeys(reasons)), last_error=last_error)
