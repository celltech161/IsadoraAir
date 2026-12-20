#!/usr/bin/env python3
# -*- coding: utf-8 -*-
#
# Combined Weather/AMBER spoken-alert coordinator
# ------------------------------------------------
# The ONE producer of WxAlert/wx_alert.flac.  Both pollers run it (and wait
# for it) after every cycle -- update_local_wx_data.py (NWS watches/
# warnings) and amber_poll.py (AMBER/BLU/MEP) -- and amber_alert.py is now
# only a compatibility wrapper around it.  Each run, under one coordinator
# lock:
#
#   1. reads BOTH source snapshots (active_watches_warnings.json,
#      active_amber_alerts.json): an alert's full description while it is
#      current, its short reminder while the alert is in effect (iWeather
#      NWS records: message expiry, event end, 24-hour stale ceiling); an
#      entry without any expiration is conservatively excluded (logged);
#   2. records whether the pending generation has aired (the engine's
#      actual air-start evidence, via manage.py wx_alert_delivery): its full
#      readings are then "announced" and never read again unless the alert
#      changes materially;
#   3. decides what to say (desired_items): the full description of every
#      alert that is new or materially changed, with the reminders of the
#      others; else, with timed reminders on, the reminders once the
#      interval since the last aired alert has passed; else nothing;
#   4. compares it with WEATHER_DATA_DIR/wx_alert_state.json
#      (isadoraair/wx_alert_state.py) and:
#        * unchanged and not yet aired -> no synthesis, no publication;
#          re-send the idempotent engine nudge (the engine queues nothing
#          for an already-queued/claimed generation);
#        * nothing to say -> mark the announcement inactive (a new
#          generation): the engine refuses to start any pending occurrence;
#        * changed -> synthesize every clip, concatenate one calibrated
#          FLAC, re-check that the sources did not change meanwhile,
#          publish through publish_weather_asset (atomic, last-known-good),
#          record the new generation, then nudge the engine.
#   A failure at any step leaves the recorded generation unchanged, so the
#   next poll cycle retries; a failed nudge is retried by the next cycle's
#   unchanged-state nudge.
#
# First run (no state file) and the upgrade from an r0165 record: the
# alerts in effect are recorded as already announced -- the pre-existing
# "first run is silent" rule -- and every later genuine change is announced.
#
# Author: Justin Reed

import fcntl
import json
import logging
import os
import shutil
import subprocess
import sys
import time
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))
from isadoraair import wx_alert_state
from isadoraair.engine_commands import enqueue_engine_command
import delivery
from delivery import deliver
import speech_audio
import voices
from voices import VoiceResolutionError, resolve_voice
from wxconfig import load_weather_config, resolve_weather_data_dir

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [wx_alert] %(message)s",
)
log = logging.getLogger(__name__)

# ---------------- CONFIGURATION ----------------

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = resolve_weather_data_dir()

STATE_FILE = wx_alert_state.state_path(DATA_DIR)
# In the shared data directory (not /tmp), and never unlinked: a waiter
# must always contend on the same inode as the holder.
LOCKFILE = DATA_DIR / ".wx_alert_coordinator.lock"
LOCK_WAIT_SECONDS = 150

TMP_DIR = "/tmp/syndicated-wx-alert"
COMBINED_OUTPUT = os.path.join(TMP_DIR, "wx_alert.flac")

CATEGORY_CODE = wx_alert_state.CATEGORY_CODE
DEST_FILENAME = wx_alert_state.AUDIO_FILENAME
TITLE = "Weather Alert"



class CoordinatorLockTimeout(RuntimeError):
    pass


def acquire_lock(path, wait_seconds=LOCK_WAIT_SECONDS):
    """Blocking (bounded) exclusive lock: a second run waits for the first
    and then decides from the NEWEST snapshots, instead of being dropped."""
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    f = open(path, "a")
    deadline = time.monotonic() + wait_seconds
    while True:
        try:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return f
        except BlockingIOError:
            if time.monotonic() >= deadline:
                f.close()
                raise CoordinatorLockTimeout(f"coordinator lock not obtained within {wait_seconds}s")
            time.sleep(0.5)

# ---------------- SOURCES ----------------
#
# Source states (isadoraair/wx_alert_state.py).  The two sources are
# independent.  A source the operator switched off is known to be empty.  A
# missing, malformed or pre-r0137 snapshot is UNKNOWN: it never counts as "no
# alerts" and never holds up the other source.  What it had in a pending
# announcement is kept until those items' own deadlines, its record of what
# already aired is kept, and it is reconciled when it can be read again.

SOURCE_DIR = DATA_DIR
SOURCE_SWITCHES = {"nws": ("nws_alerts_enabled", "alerts_enabled"), "amber": ("amber_enabled",)}


def _disabled_sources():
    """The sources the operator has switched off.  Asked unless both snapshots
    are confirmed-empty lists, when the answer changes nothing."""
    if all(wx_alert_state.read_snapshot(Path(SOURCE_DIR) / wx_alert_state.SOURCE_FILES[s], s)
           == ([], wx_alert_state.OK) for s in wx_alert_state.SOURCE_ORDER):
        return ()
    try:
        cfg = load_weather_config()
    except Exception as e:
        log.error("Could not read the Weather settings (%s); treating both alert sources as on.", e)
        return ()
    return tuple(s for s, keys in SOURCE_SWITCHES.items() if any(cfg.get(k) is False for k in keys))


def effective_alerts(now, disabled=None):
    """(alerts, sources, excluded); alerts is None only while no source is known."""
    if disabled is None:
        disabled = _disabled_sources()
    alerts, sources, excluded = wx_alert_state.effective_alerts(SOURCE_DIR, now, disabled=disabled)
    for source, key, why in excluded:
        log.warning("Excluded %s alert %s from the spoken announcement: %s", source, key, why)
    return alerts, sources, excluded


def content_fingerprint(items):
    return wx_alert_state.content_fingerprint(items)


def _alert_summary(items):
    return [
        {"source": i["source"], "key": i["key"], "event": i.get("event") or "", "kind": i["kind"],
         "deadline": i.get("deadline")}
        for i in items
    ]

# ---------------- WHAT TO SAY ----------------
#
# iWeather: an alert's full description is read when it is new or materially
# changed (its ``material``: the hazard, what NWS says and advises, the
# advertised end, the areas -- an added area is new, a removed one is not), and
# only until that reading has actually aired (``announced``, recorded from
# the engine's air-start evidence).  An announcement mentions the other alerts
# in effect by their short reminder.  A routine refresh, a reorder, a change
# of the station's areas or wording is never material.  With timed reminders
# on (stations without Weather rotation slots) a reminder of every NWS alert in
# effect airs once the interval has passed since the last alert that aired;
# it never replaces an announcement that has not aired.  AMBER alerts are
# read in full when new or changed and are never reminded.


_alert_id = wx_alert_state.alert_id
_covered = wx_alert_state.covered


def _announced(state):
    value = (state or {}).get("announced")
    return {k: [r for r in v if isinstance(r, dict)] for k, v in value.items()
            if isinstance(k, str) and isinstance(v, list)} if isinstance(value, dict) else {}


def _prune(announced, alerts, now):
    """Forget what was read of an alert once it has ended: kept while the alert is in effect (its end refreshed),
    and after that until the end it had."""
    ends = {}
    for alert in alerts:
        ends[_alert_id(alert)] = max(ends.get(_alert_id(alert), alert["until"]), alert["until"])
    kept = {}
    for key, records in announced.items():
        result = []
        for record in records:
            until = wx_alert_state.parse_ts(record.get("until"))
            if key in ends:
                until = max(until, ends[key]) if until else ends[key]
            if until is not None and until > now:
                result.append({**record, "until": wx_alert_state.format_ts(until)})
        if result:
            kept[key] = result
    return kept


def _item(alert, kind):
    deadline = wx_alert_state.item_deadline(alert, kind)
    return {**wx_alert_state.item(alert, kind), "event": alert["event"],
            "material": alert["material"] if kind == wx_alert_state.FULL else None,
            "until": wx_alert_state.format_ts(alert["until"]),
            "deadline": wx_alert_state.format_ts(deadline)}


def _timed_interval():
    """The timed reminder interval, or None while timed reminders are off."""
    try:
        cfg = load_weather_config()
    except Exception as e:
        log.error("Could not read the Weather settings (%s); no timed reminder this pass.", e)
        return None
    if not cfg.get("timed_reminders_enabled"):
        return None
    minutes = cfg.get("timed_reminder_interval_minutes")
    return timedelta(minutes=minutes if type(minutes) is int and minutes > 0 else 30)


def desired_items(state, alerts, now):
    """What the announcement should say now ([] = nothing to air)."""
    announced = _announced(state)
    new = [i for i, a in enumerate(alerts) if a["text"] and not _covered(a, announced)]
    if new:
        # What is new first (in priority order), then the alerts already read, by their reminders.
        return ([_item(alerts[i], wx_alert_state.FULL) for i in new]
                + [_item(a, wx_alert_state.REMINDER) for i, a in enumerate(alerts)
                   if i not in new and a["source"] == "nws" and a["reminder"]])
    reminders = [_item(a, wx_alert_state.REMINDER) for a in alerts if a["source"] == "nws" and a["reminder"]]
    if not reminders:
        return []
    interval = _timed_interval()
    if interval is None:
        return []
    pending = _pending(state)
    if pending and all(i.get("kind") == wx_alert_state.REMINDER for i in state.get("items") or ()):
        return reminders                       # a reminder that has not aired yet stays due
    last = wx_alert_state.parse_ts((state or {}).get("last_delivered_at"))
    if pending or (last is not None and now < last + interval):
        return []
    return reminders


def _pending(state):
    return bool(state and state.get("active") and not state.get("delivered_at"))


def _retained(state, sources, now):
    """The pending announcement's items from a source that cannot be read now:
    kept, each until its own deadline, rather than dropped for want of a file."""
    if not _pending(state):
        return []
    unknown = wx_alert_state.unknown_sources(sources)
    return [i for i in state.get("items") or () if isinstance(i, dict) and i.get("source") in unknown
            and (wx_alert_state.parse_ts(i.get("deadline")) or now) > now]


def compose(state, alerts, sources, now):
    """``desired_items`` from what is known, with the retained items in their
    places: descriptions first (NWS before AMBER), then reminders."""
    items = desired_items(state, alerts, now)
    kept = _retained(state, sources, now)
    if not kept:
        return items
    merged = items + kept
    order = wx_alert_state.SOURCE_ORDER.index
    return (sorted((i for i in merged if i["kind"] == wx_alert_state.FULL), key=lambda i: order(i["source"]))
            + [i for i in merged if i["kind"] != wx_alert_state.FULL])

# ---------------- RENDERING ----------------

def synthesize_clip(text, voice, out_path):
    """Synthesis itself is voices.synthesize()'s job, via the canonical
    shared TTS CLI."""
    return voices.synthesize(text, out_path, voice)


def concat_clips(clip_paths, output_path, voice=None):
    """Concatenate the per-alert WAV clips into one calibrated FLAC via ffmpeg."""
    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    list_path = output_path + ".list.txt"

    def esc(path):
        return path.replace("'", "'\\''")

    try:
        with open(list_path, "w", encoding="utf-8") as f:
            for path in clip_paths:
                f.write("file '%s'\n" % esc(path))
    except Exception as e:
        log.error("Failed to write concat list %s: %s", list_path, e)
        return False

    try:
        # One calibrated encode for the whole concatenated alert: gain + peak limiter, then the 1 s lead-in
        # once ahead of everything (see lib/speech_audio.py).
        speech_audio.encode_flac(
            ["-f", "concat", "-safe", "0", "-i", list_path], output_path,
            speech_audio.gain_db_for("alert", voice),
            {"artist": TITLE, "title": TITLE},
        )
        return True
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
        log.error("ffmpeg concat failed building %s: %s", output_path, e)
        return False
    finally:
        try:
            os.remove(list_path)
        except OSError:
            pass


def fire_insert_urgent():
    """Idempotent synchronization nudge: the engine reads the current state
    record itself, so a delayed or repeated nudge can only converge on the
    newest generation."""
    enqueue_engine_command(
        {"command": "insert_urgent", "category": CATEGORY_CODE}
    )
    log.info("Queued insert_urgent synchronization for category %s", CATEGORY_CODE)


def render(alerts):
    """All-or-nothing: every clip must synthesize, or nothing is
    concatenated/published. ``alerts`` are the items to say (each with its
    ``text``). Returns (output_path, voice) or (None, None)."""
    try:
        cfg = load_weather_config()
        slot, voice = resolve_voice(cfg, "auto")
    except VoiceResolutionError as e:
        log.error("Voice resolution failed: %s; aborting -- no clips synthesized.", e)
        return None, None
    log.info("Building %d alert clip(s) with voice=%s", len(alerts), voice["name"])

    os.makedirs(TMP_DIR, exist_ok=True)
    clip_paths = []
    seen = set()
    for i, alert in enumerate(alerts):
        wav_path = os.path.join(TMP_DIR, "clip_%02d.wav" % i)
        text = alert["text"]
        if alert["source"] == "nws" and alert.get("kind", wx_alert_state.FULL) == wx_alert_state.FULL:
            text = wx_alert_state.nws_segment_text(text, alert["key"], seen)
        result = synthesize_clip(text, voice, wav_path)
        if not result:
            log.error(
                "Synthesis failed for %s %s (%s) -- aborting the whole announcement; "
                "the previous wx_alert.flac (if any) is left untouched.",
                alert["source"], alert.get("event") or alert["key"], result.reason,
            )
            return None, None
        clip_paths.append(wav_path)
        log.info("Synthesized: %s %s -> %s", alert["source"], alert.get("event") or alert["key"], wav_path)

    if not concat_clips(clip_paths, COMBINED_OUTPUT, voice):
        log.error("Concat failed; nothing published. Previous wx_alert.flac (if any) is untouched.")
        return None, None
    return COMBINED_OUTPUT, voice

# ---------------- STATE ----------------

def _write(state, **changes):
    new = dict(state or {})
    new.update(changes)
    new["updated_at"] = wx_alert_state.format_ts(wx_alert_state.now_utc())
    wx_alert_state.write_state(STATE_FILE, new)
    return new


def _note_error(state, message):
    """Record a failure for diagnostics WITHOUT advancing the generation."""
    if state is None:
        return state
    try:
        return _write(state, last_error=message)
    except Exception as e:
        log.error("Could not record coordinator error in %s: %s", STATE_FILE, e)
        return state


def _nudge(state, delivery_known=True):
    """Record a genuine command failure without advancing or republishing its pending generation."""
    try:
        fire_insert_urgent()
    except Exception as e:
        message = f"Engine synchronization nudge failed ({e}); retried next cycle."
        log.error("%s", message)
        if not delivery_known:
            message += " Announcement delivery unknown (asked again next pass)."
        _note_error(state, message)
        return False
    if delivery_known and state.get("last_error"):
        _write(state, last_error=None)
    return delivery_known


def _refresh_observations(state, base):
    """Keep the diagnostic source/exclusion observations and the delivery record current without touching the
    generation."""
    if any(state.get(k) != v for k, v in base.items()) or state.get("last_error"):
        _write(state, last_error=None, **base)


def _record_delivery(state, alerts, now):
    """``(state, known)``: when the pending generation has aired, its full readings become ``announced`` and it is
    retired (an aired generation never opens again).  ``known`` is False when delivery could not be asked."""
    if not _pending(state) or not state.get("published_at"):
        return state, True
    try:
        aired = delivery.alert_aired_at(state["published_at"])
    except Exception as e:
        log.error("Could not ask whether announcement generation %s aired (%s); asked again next pass.",
                  state.get("generation"), e)
        return state, False
    if aired is None:
        return state, True
    announced = _announced(state)
    for item in state.get("items") or ():
        if isinstance(item, dict) and item.get("kind") == wx_alert_state.FULL and item.get("material"):
            records = announced.setdefault(f"{item.get('source')}|{item.get('key')}", [])
            if not any(r.get("material") == item["material"] for r in records):
                records.append({"material": item["material"], "until": item.get("until")})
    stamp = wx_alert_state.format_ts(aired)
    log.info("Announcement generation %s aired at %s.", state.get("generation"), stamp)
    return _write(state, active=False, delivered_at=stamp, last_delivered_at=stamp,
                  announced=_prune(announced, alerts, now)), True


def _with_announced(announced, alerts):
    """``announced`` with every current full description recorded as read."""
    for alert in alerts:
        if alert["text"] and not _covered(alert, announced):
            announced.setdefault(_alert_id(alert), []).append(
                {"material": alert["material"], "until": wx_alert_state.format_ts(alert["until"])})
    return announced


def _finish_baseline(state, alerts, sources):
    """A source that could not be read at the first run is taken as already
    read the first time it can be, as the other was."""
    waiting = state.get("awaiting_baseline") or []
    arrived = [s for s in waiting if s not in wx_alert_state.unknown_sources(sources)]
    if not arrived:
        return state
    log.info("First readable %s snapshot: its alerts in effect are recorded as already announced.",
             " and ".join(arrived))
    return _write(state, announced=_with_announced(_announced(state), [a for a in alerts if a["source"] in arrived]),
                  awaiting_baseline=[s for s in waiting if s not in arrived])


def _silent_baseline(state, alerts, now, base, *, generation, why):
    """Take every alert in effect as already read (first run, or the upgrade from an r0165 record)."""
    announced = _with_announced({}, alerts)
    _write(None,
           awaiting_baseline=sorted(wx_alert_state.unknown_sources(base["sources"])), generation=generation, fingerprint="", items=[], active=False, baseline=True,
           alerts=[], valid_until=None, published_at=None, audio=None, last_error=None,
           announced=announced, delivered_at=None, last_delivered_at=wx_alert_state.format_ts(now), **base)
    log.info("%s: the %d alert(s) in effect are recorded as already announced.", why, len(alerts))


def coordinate(now=None):
    """One coordinator pass (caller holds the lock). Returns True on success
    (including every benign no-op), False on a failure the next cycle retries."""
    fixed_now, now = now, now or wx_alert_state.now_utc()
    state, state_error = wx_alert_state.read_state(STATE_FILE, accept_legacy=True)
    alerts, sources, excluded = effective_alerts(now)
    unreadable = {k: v for k, v in sources.items() if v.startswith("malformed")}
    if alerts is None:
        if unreadable:
            message = f"source snapshot unreadable: {unreadable}"
            log.error("%s -- the announcement state is left unchanged.", message)
            _note_error(state if state_error is None else None, message)
            return False
        # Missing (never produced, or lost) or pre-r0137: unknown, never empty.
        # With neither source known nothing is decided: an existing state is
        # left unchanged (an upgrade-window LEGACY snapshot is rewritten by the
        # next NWS poll; a lost snapshot is reported).
        log.info("No alert source is known yet (%s); announcement state unchanged.", sources)
        if state is not None and state_error is None and wx_alert_state.MISSING in sources.values():
            _note_error(state, f"source snapshot missing: {sources}")
        return True
    if wx_alert_state.unknown_sources(sources):
        log.log(logging.ERROR if unreadable else logging.WARNING,
                "An alert source cannot be read (%s); the other carries on.", sources)
    decided = _decide(state, state_error, alerts, sources, excluded, now, fixed_now)
    return decided and not unreadable


def _decide(state, state_error, alerts, sources, excluded, now, fixed_now):
    base = {"sources": sources, "excluded": [list(x) for x in excluded]}

    if state is None and state_error == "missing":
        _silent_baseline(None, alerts, now, base, generation=0, why="First run")
        return True
    if state_error == "legacy":
        _silent_baseline(state, alerts, now, base, generation=int(state.get("generation") or 0) + 1,
                         why="Upgraded the r0165 announcement record")
        return True
    if state is None:
        log.error("Alert state %s is %s; rebuilding it from the current sources.", STATE_FILE, state_error)
        state = {"generation": 0, "fingerprint": None, "active": False, "baseline": False}

    state, delivery_known = _record_delivery(state, alerts, now)
    if not delivery_known:
        state = _note_error(state, "announcement delivery unknown (asked again next pass)")
    generation = int(state.get("generation") or 0)
    state = _finish_baseline(state, alerts, sources)
    items = compose(state, alerts, sources, now)
    fingerprint = content_fingerprint(items)
    announced = _prune(_announced(state), alerts, now)
    if announced != _announced(state):
        state = _write(state, announced=announced)

    if not items:
        if state.get("active"):
            _write(state, generation=generation + 1, fingerprint="", items=[], active=False, baseline=False,
                   alerts=[], valid_until=None, published_at=None, audio=None, delivered_at=None,
                   last_error=None, **base)
            log.info("Nothing to announce: announcement generation %d is inactive; "
                     "no pending occurrence may start.", generation + 1)
        elif delivery_known:
            _refresh_observations(state, base)
        return delivery_known

    if _pending(state) and fingerprint == state.get("fingerprint"):
        published = wx_alert_state.audio_identity(delivery.LIBRARY_ROOT / CATEGORY_CODE / DEST_FILENAME)
        expected = state.get("audio") or {}
        if published is not None and (published["size"], published["mtime_ns"]) == (
            expected.get("size"), expected.get("mtime_ns")
        ):
            summary = _alert_summary(items)
            valid_until = _valid_until(items)
            if (summary != state.get("alerts") or valid_until != state.get("valid_until")
                    or any(state.get(k) != v for k, v in base.items())):
                state = _write(state, alerts=summary, valid_until=valid_until, items=items, **base)
            return _nudge(state, delivery_known)
        log.warning("Published wx_alert.flac no longer matches generation %d; republishing.", generation)

    return _publish(state, generation, items, fingerprint, base, fixed_now) and delivery_known


def _valid_until(items):
    return wx_alert_state.format_ts(min(wx_alert_state.parse_ts(i["deadline"]) for i in items))


def _still(state, fingerprint, base, now):
    """Do the current sources still ask for the content ``fingerprint``?"""
    latest, sources, _excluded = effective_alerts(now, disabled=_disabled(base))
    return latest is not None and content_fingerprint(compose(state, latest, sources, now)) == fingerprint


def _publish(state, generation, items, fingerprint, base, now=None):
    output, voice = render(items)
    if output is None:
        _note_error(state, "synthesis failed")
        return False

    # Stale-render guard: the sources may have changed while we synthesized.
    # (A change DURING publication below is caught by the engine, which
    # authorizes playback only while the current sources still say every item
    # of this generation; the next pass then republishes.)
    if not _still(state, fingerprint, base, now or wx_alert_state.now_utc()):
        log.info("Alert sources changed during synthesis; this candidate is discarded unpublished -- "
                 "the next coordinator pass publishes the latest content.")
        return True

    try:
        dest, identity = deliver(
            output, CATEGORY_CODE, DEST_FILENAME,
            producer="wx_alert.py", voice=voice["name"],
            source_kind="event", alert_family=_alert_family(items), with_audio_identity=True,
        )
    except Exception as e:
        log.error("Could not confirm announcement delivery (%s); generation unchanged, retrying next cycle.", e)
        _note_error(state, f"publication not confirmed: {e}")
        return False
    if wx_alert_state.audio_identity(dest) != identity:
        log.error("The published audio no longer matches %s; generation unchanged, retrying next cycle.", dest)
        _note_error(state, "published audio identity no longer matches the destination")
        return False

    new_generation = generation + 1
    try:
        published_state = _write(state, generation=new_generation, fingerprint=fingerprint, items=items, active=True,
               baseline=False, alerts=_alert_summary(items), valid_until=_valid_until(items),
               published_at=wx_alert_state.format_ts(wx_alert_state.now_utc()), delivered_at=None,
               audio=identity, last_error=None, **base)
    except OSError:
        log.exception("Announcement audio was published, but its state write failed; the next cycle will recheck it.")
        return False
    log.info("Published announcement generation %d (%s) to %s", new_generation,
             ", ".join(f"{i['source']}:{i.get('event') or i['key']} ({i['kind']})" for i in items), dest)
    if not _still(state, fingerprint, base, wx_alert_state.now_utc()):
        # A poller committed newer source content while publication ran. The
        # engine already refuses this generation (its items no longer match the
        # sources); the pass that poller started replaces it.
        log.info("Alert sources changed during publication of generation %d; it is not authorized for "
                 "playback and will be replaced by the next coordinator pass.", new_generation)
        return True
    return _nudge(published_state)


def _disabled(base):
    return tuple(k for k, v in (base.get("sources") or {}).items() if v == wx_alert_state.DISABLED)


def _alert_family(alerts):
    families = {a["source"] for a in alerts}
    if families == {"nws"}:
        return "nws_watch_warning"
    if families == {"amber"}:
        return "ipaws_amber"
    return "combined"

# ---------------- MAIN ----------------

def main():
    """Returns True on success (including benign no-ops), False on a real
    failure (the next poll cycle retries)."""
    try:
        lock = acquire_lock(LOCKFILE)
    except CoordinatorLockTimeout as e:
        log.error("%s; the next poll cycle retries.", e)
        return False
    ok = True
    try:
        ok = coordinate()
    except Exception:
        log.exception("Fatal error in the alert coordinator")
        ok = False
    finally:
        # TMP_DIR is exclusive to this script -- /tmp is tmpfs
        # (RAM-backed) on this box.
        shutil.rmtree(TMP_DIR, ignore_errors=True)
        try:
            lock.close()
        except Exception:
            pass
    return ok


if __name__ == "__main__":
    sys.exit(0 if main() else 1)
