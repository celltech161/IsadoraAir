import json
import time
from datetime import timedelta
from enum import Enum
from pathlib import Path

from django.conf import settings
from django.db import close_old_connections, connection, transaction
from django.db.utils import OperationalError
from django.utils import timezone

from isadoraair.announcements import (
    AnnouncementTrackMetadata,
    SpeechSpliceAnnouncement,
    render_announcement,
)
from isadoraair.tts.errors import TTSConfigurationError
from library.models import LogItem, PlaylistLog, RecencyConfig, Track
from library.services import media_holds
from library.services.log_builder import get_recent_exclusions, get_separation
from library.services.hour_refill_causality import (
    record_request_substitution_cause,
    request_substitution_from_memory,
)
from library.services.related_artists import track_identity_keys
from monitoring.models import SystemEvent, emit_event

from . import dedication_text
from .dedication_text import DedicationTextPolicyError
from .models import SongRequest, WebRequestConfig


class DedicationSynthesisOutcome(Enum):
    """Explicit tri-state result of one synthesize_dedication_intro()
    call. Callers must branch on explicit identity/equality comparison
    against these members (e.g. `outcome is DedicationSynthesisOutcome.
    SYNTHESIZED`), never on truthiness -- an ordinary Python Enum
    member is truthy regardless of which one it is, so a truthiness
    check would treat every outcome, including POLICY_SUPPRESSED, as
    "success". generate_dedication_intros.py must name the outcome it
    means, since exactly one of these three must NOT consume one of
    the command's five expensive-attempt slots per run (see
    POLICY_SUPPRESSED)."""

    #: A Track was rendered and attached to this request.
    SYNTHESIZED = "synthesized"
    #: A real synthesis attempt happened -- shared TTS/ffmpeg ran, or
    #: would have but for a configuration problem (e.g. no voice
    #: selected) -- and did not end in an attached Track (transient
    #: failure, or this request lost the CAS race to another caller).
    #: Retried next cycle; DOES consume an attempt slot, same as before
    #: this outcome type existed.
    FAILED = "failed"
    #: A deterministic text-policy violation (invalid station template,
    #: or listener/track text over the local on-air length policy) was
    #: caught entirely in-process, before shared TTS was ever invoked.
    #: Retried next cycle at effectively no cost; must NEVER consume an
    #: attempt slot -- see dedication_text.DedicationTextPolicyError.
    POLICY_SUPPRESSED = "policy_suppressed"


# How long a policy-suppression warning for the SAME request is allowed
# to stay "already reported" before another one is emitted. monitoring.
# emit_event() itself only coalesces repeat emissions of the same
# dedupe_key onto one row within its own 60-second window (see
# monitoring/models.py) -- outside that window it starts a brand new
# SystemEvent row. generate_dedication_intros runs roughly every 15
# seconds, and a policy-suppressed request can legitimately sit
# scheduled for hours (fail-open: the song keeps airing normally), so
# without an extra feature-level gate this would create a fresh
# SystemEvent row about once a minute for as long as the request
# waits. This reads the EXISTING SystemEvent table as a throttle --
# monitoring.emit_event()'s own behavior, table, and coalescing window
# are untouched, and no new schema is added for this.
_POLICY_SUPPRESSION_REPORT_INTERVAL = timedelta(minutes=30)


def _report_policy_suppression_if_due(req, exc):
    """Best-effort only, and must NEVER raise. This is diagnostics,
    called from inside synthesize_dedication_intro's `except
    DedicationTextPolicyError` handler -- an exception escaping here
    would NOT be caught by that same try statement's later `except
    Exception` (Python does not re-dispatch a currently-running except
    block through its own try's other clauses), so it would otherwise
    escape synthesize_dedication_intro() entirely and abort the
    management-command run despite the underlying dedication condition
    being intentionally non-fatal.

    A failure anywhere in the SystemEvent throttle lookup/decision
    (querying SystemEvent, evaluating the 30-minute window) is
    swallowed and falls back to reporting unthrottled -- emit_event()
    itself is documented as non-throwing (see monitoring/models.py),
    so this degrades a genuinely broken throttle to "noisier but still
    reported," never to "an intro suppression this cycle silently
    crashes dedication processing for the rest of the run."""
    dedupe_key = f"webrequests|dedication-policy-suppressed|{req.id}"
    detail = {"request_id": req.external_request_id, "error": str(exc)}
    try:
        last_event = (
            SystemEvent.objects.filter(dedupe_key=dedupe_key)
            .order_by("-created_at")
            .first()
        )
        if last_event is not None:
            last_activity = last_event.last_repeated_at or last_event.created_at
            if last_activity >= timezone.now() - _POLICY_SUPPRESSION_REPORT_INTERVAL:
                return  # already reported recently for this exact request -- stay quiet
        emit_event(
            category="webrequests",
            level="warning",
            title="Dedication intro suppressed by text policy",
            detail=detail,
            dedupe_key=dedupe_key,
        )
    except Exception:
        # The throttle lookup itself (not emit_event, which does not
        # raise) is the only realistic failure point above, but this
        # is diagnostics -- treat ANY failure here the same way:
        # report unthrottled rather than let it escape.
        emit_event(
            category="webrequests",
            level="warning",
            title="Dedication intro suppressed by text policy",
            detail=detail,
            dedupe_key=dedupe_key,
        )

DEDICATION_ROOT = Path(settings.LIBRARY_ROOT) / "Dedications"
# Linear true-peak ceiling for generated dedication intros (about -1.5 dBFS). Calibrated 2026-11-11 on the 28
# intros then on the station: 9 exceeded -1 dBTP and 3 reached 0 dBTP; at this ceiling every one was at or below
# -1.3 dBTP with at most 0.1 LU of loudness change.
DEDICATION_PEAK_CEILING = 0.84

# Same path engine.py's STATE_PATH writes to -- redefined here rather
# than imported, since library.services.engine imports FROM this module
# (maybe_schedule_song_request) and importing engine.py back would be
# circular. Just a plain path constant, safe to duplicate.
ENGINE_STATE_PATH = Path("/run/isadoraair/engine_state.json")
# If the engine hasn't written a fresh state in this long, don't trust
# it (crashed/hung) -- fall back to the static schedule instead.
STATE_STALENESS_SECONDS = 30

# Postgres SQLSTATE for "lock not available" -- fired identically
# whether contention is immediate (NOWAIT) or a bounded lock_timeout
# expires, so one check covers both acquisition strategies below.
_LOCK_NOT_AVAILABLE = "55P03"

# Distinct sentinel maybe_schedule_song_request can return instead of a
# LogItem: "we genuinely don't know if this row's data is current right
# now -- do not use ANY version of it for playback." Deliberately not a
# fresh unlocked read (see maybe_schedule_song_request's docstring) --
# an unlocked read while another transaction is still uncommitted would
# just return the same pre-contention data, offering no real guarantee.
SCHEDULING_CONTENDED = object()


def _read_engine_state():
    """Parses engine_state.json if it exists and is fresh; None
    otherwise (missing, unparseable, or the engine hasn't written a
    fresh tick in STATE_STALENESS_SECONDS -- crashed/hung). Shared by
    every function below that needs to know what the running engine is
    actually doing right now, so there's exactly one definition of
    "trustworthy state" across all of them."""
    try:
        state = json.loads(ENGINE_STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if time.time() - state.get("timestamp", 0) > STATE_STALENESS_SECONDS:
        return None
    return state


def _live_eta_datetime(log_item_id):
    """Real-world air time for `log_item_id`, from the running engine's
    own drift-corrected eta_seconds (engine_state.json, written by
    _write_state every poll tick) rather than the static
    LogItem.scheduled_time baked in when the hour's log was built. Real
    playback drifts from that original plan over a broadcast hour
    (crossfade points and actual track durations don't line up exactly
    with the built schedule) -- exactly the gap an operator caught live
    comparing this feature's estimate against the real "Coming Up"
    dashboard, which already computes its "Time On" column this same
    way. Returns None (caller falls back to scheduled_time) if the
    engine isn't running, the state is stale, or the item isn't in its
    current preview (e.g. a later hour the engine hasn't loaded yet)."""
    state = _read_engine_state()
    if state is None:
        return None

    for deck in state.get("decks", {}).values():
        if deck and deck.get("log_item_id") == log_item_id:
            return timezone.now()  # already airing

    for item in state.get("queue", []):
        if item.get("item_id") == log_item_id:
            return timezone.now() + timedelta(seconds=item.get("eta_seconds", 0))

    return None


def estimate_air_time(log_item):
    """Best available air-time estimate for `log_item` -- the running
    engine's live, drift-corrected ETA when available, else the static
    scheduled_time it was built with. Shared by both scheduling sites
    so a requester sees the same kind of number the real dashboard
    shows, not the log-build-time plan."""
    return _live_eta_datetime(log_item.id) or log_item.scheduled_time


def track_is_available(track):
    """Ready to air right now, independent of recency: deleted,
    ready2air flipped off, recategorized out of music, its file gone, or
    an operator's hold are permanent-until-fixed problems -- unlike recency, which is
    temporary and time-shifting and shouldn't invalidate an
    already-committed schedule slot the same way. Factored out of
    is_track_eligible_at's first three checks so both real scheduling
    and reconciliation's "is this still airable" check share one
    definition instead of two that could drift apart."""
    if track is None or not track.ready2air:
        return False
    if track.category_id is None or track.category.kind.code != "music":
        return False
    return bool(track.filepath) and Path(track.filepath).is_file() and not media_holds.is_held(track.pk)


def is_track_eligible_at(track, target_datetime, recency_cfg):
    """Would `track` actually be allowed to air at `target_datetime`
    right now -- available (see track_is_available) and not
    recency-blocked (get_separation/get_recent_exclusions, the same
    functions log_builder itself uses for a normal rotation pick,
    evaluated relative to target_datetime rather than always "now" -- a
    track blocked at the current moment can still be legitimately
    eligible at a slot far enough in the future). Shared between
    maybe_schedule_song_request (real scheduling, checked against
    max(now, the target slot's own scheduled_time) -- see its
    docstring) and refresh_song_request_statuses' advisory estimate
    pass (checked against each candidate future slot's own time, so the
    estimate it shows a requester doesn't promise a slot recency would
    actually block)."""
    if not track_is_available(track):
        return False

    artist_sep, title_sep = get_separation(track.category, recency_cfg)
    # get_recent_exclusions' second return value is a set of normalized
    # IDENTITY KEYS (log_builder's related_artists integration), not
    # artist ids -- a track conflicts if its own identity set (primary
    # artist + related artists) intersects the excluded set, same
    # mutual semantics the real rotation picker uses. See
    # related_artists.track_identity_keys.
    exclude_track_ids, exclude_identity_keys = get_recent_exclusions(
        target_datetime, artist_sep, title_sep, set(), set(),
    )
    if track.id in exclude_track_ids:
        return False
    track_keys = track_identity_keys(
        track.artist.name if track.artist_id else None, track.related_artists,
    )
    return not (track_keys & exclude_identity_keys)


def classify_log_item(log_item, state):
    """Classifies one LogItem against a single engine_state.json
    snapshot (the caller reads it ONCE per command run and passes the
    same `state` to every call in that run, so every request/candidate
    considered in one run is judged against the same reality instead of
    a torn snapshot from a mid-run rewrite by the engine):

      AIRING   -- present on a deck right now.
      QUEUED   -- present in the engine's live upcoming queue.
      FUTURE   -- belongs to an hour strictly newer than the engine's
                  current active hour -- the engine hasn't loaded it
                  yet, but nothing says it's invalid (e.g. an admin
                  built and approved it well ahead of time).
      STRANDED -- log_item is None, its PlaylistLog isn't approved (so
                  the engine will never load it as-is), or it belongs
                  to the active hour or an OLDER one but isn't airing
                  or queued -- the engine's active queue has already
                  moved past it without ever playing it.
      UNKNOWN  -- state is missing/stale, and none of the
                  state-independent checks above already resolved it.
                  Callers must NOT treat this as stranded -- only skip
                  and recheck next cycle."""
    if log_item is None:
        return "STRANDED"
    if log_item.playlist_log.status != "approved":
        return "STRANDED"
    if state is None:
        return "UNKNOWN"

    for deck in state.get("decks", {}).values():
        if deck and deck.get("log_item_id") == log_item.id:
            return "AIRING"
    if any(item.get("item_id") == log_item.id for item in state.get("queue", [])):
        return "QUEUED"

    if state.get("date") is None or state.get("hour") is None:
        return "UNKNOWN"
    active_key = (state["date"], state["hour"])
    item_key = (log_item.playlist_log.date.isoformat(), log_item.playlist_log.hour)
    return "FUTURE" if item_key > active_key else "STRANDED"


def mark_song_requests_aired(log_item, aired_at):
    """Promotes every SongRequest scheduled into log_item to fulfilled,
    at its authoritative first-real-buffer air start. The engine calls this
    inside the same transaction that writes LogItem.played_at, Track
    accounting, and the occurrence's PlayEvent; it must never run at claim or
    deck-construction time.

    Filtered on BOTH log_item_id and track_id: if the LogItem's track
    changed again after this request was scheduled into it (a
    concurrent re-swap, a manual admin edit), this correctly declines
    to credit the request with a song that isn't actually what aired.
    A bulk .update() rather than a single row's .save() so multiple
    requests collapsed onto the same track (see maybe_schedule_song_
    request's collapse step) all promote together, same as scheduling."""
    SongRequest.objects.filter(
        status="scheduled", log_item_id=log_item.id, track_id=log_item.track_id,
    ).update(
        status="fulfilled", fulfilled_at=aired_at, resolved_at=aired_at,
        estimated_play_time=aired_at, status_updated_at=aired_at,
    )


def maybe_schedule_song_request(log_item, *, capture_refill_evidence=False, refill_evidence_sink=None):
    """Web Requests scheduling. If `log_item` is a music-kind slot in
    an open request hour and there's an eligible waiting request, swaps
    the track in-place (mutating track / track_title / track_artist)
    and marks that request `scheduled` -- NOT `fulfilled`: fulfillment
    now only happens once the track reaches the authoritative real-output
    boundary (see mark_song_requests_aired, called from engine.py's
    _record_occurrence_air_start transaction).

    Called from two places:
      1. refresh_song_request_statuses (every ~20s, on every upcoming
         open/eligible LogItem within the lookahead window) -- this is
         the one that makes a scheduled request show up in "Up Next"
         well before it airs.
      2. engine.py's _start_next_track, right before _create_deck, as a
         last-second safety net for a request that only became
         eligible in the last few seconds.

    Returns the LogItem the caller must use from here on -- almost
    always a DIFFERENT Python object than the one passed in, since
    locking (below) requires a fresh database fetch. A caller that
    ignores this and keeps using its original object (as the old,
    pre-locking version of this function allowed, since it mutated the
    caller's object in place) can end up handing a stale, unswapped
    track to _create_deck while the database and public site correctly
    show the requested one -- the engine's call site MUST do
    `log_item = maybe_schedule_song_request(log_item) or log_item`.

    On genuine lock contention that doesn't clear within a short bounded
    wait, returns the SCHEDULING_CONTENDED sentinel instead of any
    LogItem at all -- see the SCHEDULING_CONTENDED docstring above for
    why a fallback read can't safely stand in here. The engine's call
    site must treat that exactly like its existing "couldn't play this
    one" path: skip _create_deck for this item entirely and move on to
    whatever's queued next. The skipped item's played_at simply stays
    NULL, same as any other unplayed item -- whatever request was
    concurrently being scheduled into it by the other transaction is
    unaffected, and reconciliation (refresh_song_request_statuses) will
    correctly pick up from wherever things land.

    Locks the target PlaylistLog row (not just the LogItem) before
    counting used capacity, so two concurrent calls targeting DIFFERENT
    LogItems in the SAME hour can't each read a stale capacity count and
    both schedule past the cap -- locking only the target LogItem would
    serialize calls to that one item but do nothing for that broader
    race. Lock order is always PlaylistLog then LogItem.

    Capacity ("max_fulfilled_per_hour") is spent by the DISTINCT LogItem
    being reserved, not by request rows: an already-reserved LogItem
    (whether reserved via a fresh swap or because rotation had already
    organically picked the same song some other pending request wants)
    lets any number of OTHER waiting requests for that same track
    collapse onto it for free -- N listeners requesting one song still
    costs exactly one slot. A LogItem being reserved for the FIRST time,
    whether via a fresh swap or as the first organic-match collapse,
    consumes exactly one unit either way -- both the primary pick and
    the collapse step are gated on the same capacity check for that
    reason (an earlier draft let collapse run completely uncapped,
    which was internally inconsistent under either possible capacity
    policy, not just imprecise under one of them).

    Recency and open_slots are checked against the TARGET SLOT's own
    hour/time (max(now, log_item.scheduled_time)), not against "now" --
    this function can be called for a LogItem well ahead of the current
    hour, and checking "now"'s open_slots membership or recency state
    against a future item's own hour was wrong.

    Wrapped in a blanket try/except: a bug in this feature must never
    be able to stop a track from starting (engine caller) or wedge the
    periodic refresh cycle (management-command caller). That outer
    handler returns the ORIGINAL log_item unchanged (not the
    SCHEDULING_CONTENDED sentinel, which is reserved specifically for
    the "we don't know if this row is current" case) -- an unexpected
    error doesn't mean the row's existing data is untrustworthy, so
    falling back to "play what was already there" remains the safer
    non-fatal default."""
    try:
        if log_item is None or log_item.track_id is None:
            return log_item
        if log_item.category_id is None or not log_item.category.kind_id:
            return log_item
        if log_item.category.kind.code != "music":
            return log_item

        close_old_connections()
        cfg = WebRequestConfig.load()
        if not cfg.enabled:
            return log_item

        recency_cfg = RecencyConfig.load()
        now = timezone.now()

        try:
            with transaction.atomic():
                with connection.cursor() as cur:
                    # Bounded wait rather than NOWAIT: gives a
                    # genuinely concurrent, short transaction (the
                    # common case) a real chance to finish and be seen,
                    # instead of failing instantly -- while still
                    # keeping the engine's playback thread from ever
                    # blocking unboundedly.
                    cur.execute("SET LOCAL lock_timeout = '250ms'")

                locked_log = PlaylistLog.objects.select_for_update().get(
                    pk=log_item.playlist_log_id, status="approved",
                )
                # of=("self",): lock only the LogItem row itself, not
                # the joined category/category__kind rows -- Postgres
                # refuses FOR UPDATE across a LEFT OUTER JOIN on a
                # nullable FK ("FOR UPDATE cannot be applied to the
                # nullable side of an outer join"), and category is
                # nullable here.
                locked_item = (
                    LogItem.objects.select_for_update(of=("self",))
                    .select_related("category", "category__kind")
                    .get(pk=log_item.pk)
                )
                # `locked_log` is already the authoritative, locked parent.
                # Cache it on the returned object without another query so a
                # later engine-thread Eject snapshot can remain ORM-free.
                locked_item.playlist_log = locked_log

                # Re-validate against the FRESH, locked row -- the
                # caller's object (checked above) may be stale by the
                # time the lock is actually acquired.
                if (
                    locked_item.played_at is not None
                    or locked_item.playback_claimed_at is not None
                    or locked_item.track_id is None
                    or locked_item.category_id is None
                    or locked_item.category.kind.code != "music"
                ):
                    return locked_item

                slot_time = timezone.localtime(locked_item.scheduled_time)
                if slot_time.weekday() * 24 + slot_time.hour not in cfg.open_slots:
                    return locked_item
                eligibility_time = max(now, locked_item.scheduled_time)

                already_reserved = SongRequest.objects.filter(
                    status="scheduled", log_item_id=locked_item.id,
                ).exists()
                used_slots = (
                    SongRequest.objects.filter(
                        status__in=("scheduled", "fulfilled"),
                        log_item__playlist_log_id=locked_log.id,
                        log_item_id__isnull=False,
                    )
                    .values("log_item_id").distinct().count()
                )
                capacity_available = already_reserved or used_slots < cfg.max_fulfilled_per_hour

                if capacity_available and not already_reserved:
                    # Same of=("self",) reasoning as locked_item above --
                    # track/track__category are both nullable FKs, so an
                    # unrestricted FOR UPDATE here hits the same Postgres
                    # outer-join restriction.
                    candidates = (
                        SongRequest.objects.select_for_update(skip_locked=True, of=("self",))
                        .filter(status__in=SongRequest.WAITING_STATUSES)
                        .exclude(track__isnull=True)
                        .select_related("track", "track__artist", "track__category", "track__category__kind")
                        .order_by("submitted_at")
                    )
                    for candidate in candidates:
                        track = candidate.track
                        if not is_track_eligible_at(track, eligibility_time, recency_cfg):
                            continue  # ineligible or recency-blocked right now -- leave waiting for a later slot

                        # Roadmap 2.27 Phase A evidence remains opt-in. With
                        # neither capture argument, default-Off callers retain
                        # the r0119 SQL/lock path and do no evidence work. The
                        # periodic reconciler sets capture_refill_evidence and
                        # writes its durable cause inside this transaction.
                        # When request capture is On, the engine instead passes
                        # refill_evidence_sink: evidence is built only from
                        # already-loaded objects and offered by a robust
                        # transaction.on_commit callback after the swap commits.
                        # A rollback offers nothing; the sink is the accepted
                        # bounded put_nowait handoff, with no cause query or
                        # insert added to the GLib timing thread.
                        commit_refill_cause = None
                        if capture_refill_evidence:
                            commit_refill_cause = record_request_substitution_cause(
                                locked_log=locked_log, locked_item=locked_item,
                                replacement_track=track, song_request=candidate, occurred_at=now,
                            )
                        elif refill_evidence_sink is not None:
                            # Engine path with capture On: build the evidence
                            # from objects already in memory (no query) and
                            # hand it over only if this swap commits. A
                            # rollback discards the callback; the callback
                            # itself is a bounded put_nowait.
                            memory_evidence = request_substitution_from_memory(
                                caller_item=log_item, locked_log=locked_log, locked_item=locked_item,
                                replacement_track=track, song_request=candidate, occurred_at=now,
                            )
                            if memory_evidence is not None:
                                commit_refill_cause = (
                                    lambda evidence=memory_evidence: transaction.on_commit(
                                        lambda: refill_evidence_sink(evidence), robust=True,
                                    )
                                )

                        locked_item.track = track
                        locked_item.track_title = track.title
                        locked_item.track_artist = track.artist.name if track.artist_id else ""
                        locked_item.save(update_fields=["track", "track_title", "track_artist",
                                                        *locked_item.forget_new_music()])

                        candidate.status = "scheduled"
                        candidate.log_item = locked_item
                        candidate.scheduled_at = now
                        candidate.fulfilled_at = None
                        candidate.resolved_at = None
                        candidate.estimated_play_time = estimate_air_time(locked_item)
                        candidate.status_updated_at = now
                        candidate.save(update_fields=[
                            "status", "log_item", "scheduled_at", "fulfilled_at",
                            "resolved_at", "estimated_play_time", "status_updated_at",
                        ])
                        if commit_refill_cause is not None:
                            commit_refill_cause()  # own savepoint; atomic with this swap
                        print(f"  Web request scheduled: {track.artist.name if track.artist_id else '?'} - {track.title} (request id={candidate.external_request_id})")
                        break

                if capacity_available:
                    # Collapse: any OTHER still-waiting request for
                    # whatever track locked_item now holds (whether
                    # just swapped above, or already there via ordinary
                    # rotation) rides along on this same slot --
                    # unconditional given capacity_available, since it
                    # doesn't consume a SECOND unit of capacity (see
                    # docstring). select_for_update(skip_locked=True)
                    # first, then update only the ids actually locked,
                    # so this can't block waiting on a row a DIFFERENT
                    # concurrent scheduling attempt holds -- the
                    # bounded-wait guarantee for the engine's caller
                    # must hold end-to-end, not just for the primary pick.
                    collapse_ids = list(
                        SongRequest.objects.select_for_update(skip_locked=True)
                        .filter(status__in=SongRequest.WAITING_STATUSES, track_id=locked_item.track_id)
                        .values_list("id", flat=True)
                    )
                    if collapse_ids:
                        SongRequest.objects.filter(id__in=collapse_ids).update(
                            status="scheduled", log_item=locked_item, scheduled_at=now,
                            fulfilled_at=None, resolved_at=None,
                            estimated_play_time=estimate_air_time(locked_item),
                            status_updated_at=now,
                        )

                return locked_item
        except OperationalError as exc:
            pgcode = getattr(getattr(exc, "__cause__", None), "pgcode", None)
            if pgcode != _LOCK_NOT_AVAILABLE:
                raise  # a real DB error -- must not be silently swallowed as "just contention"
            print(f"  Web request scheduling contended for log_item={log_item.id} -- skipping this cycle")
            return SCHEDULING_CONTENDED
    except Exception as exc:
        print(f"  Web request scheduling check failed (non-fatal): {exc}")
        emit_event(
            category="engine", level="warning",
            title="Web request scheduling check failed",
            detail={"error": str(exc), "log_item_id": getattr(log_item, "id", None)},
            dedupe_key="engine|webrequest-fulfill-error",
        )
        return log_item


def build_dedication_intro_text(track, requester_name, dedication_message, cfg=None):
    """Renders the spoken dedication/request script for `track` via the
    station-editable templates and local text policy owned by
    webrequests/dedication_text.py -- this function is now a thin
    adapter that resolves the four templates and the spoken-message
    length limit from `cfg` (loaded internally if not passed) and
    delegates everything else (placeholder substitution, "feat."
    normalization, requester/message normalization, length policy) to
    dedication_text.render_dedication_script.

    Requester_name is required on the public site (client+server
    validated there), so the no-name case isn't expected here --
    handled defensively anyway (an anonymous template, dropping the
    closing "Thanks NAME..." sentence) for consistency with how the
    site's own live preview resolves the same edge case.

    Raises dedication_text.DedicationTextPolicyError (a station
    template misconfiguration, or listener/track text that violates
    the local on-air length policy) exactly when the script cannot be
    safely rendered. Callers must treat that as an ordinary, request-
    local "no intro this time" outcome -- see synthesize_dedication_
    intro below -- never as a reason to affect the requested song's
    own scheduling or fulfillment."""
    if cfg is None:
        cfg = WebRequestConfig.load()
    return dedication_text.render_dedication_script(
        title=track.title,
        artist=track.artist.name,
        requester_name=requester_name,
        dedication_message=dedication_message,
        named_message_template=cfg.dedication_named_message_template,
        named_request_template=cfg.dedication_named_request_template,
        anonymous_message_template=cfg.dedication_anonymous_message_template,
        anonymous_request_template=cfg.dedication_anonymous_request_template,
        dedication_message_spoken_limit=cfg.dedication_message_spoken_limit,
    )


def synthesize_dedication_intro(req):
    """Render a Speech Splice and attach it with the feature-owned CAS.

    The generation command remains the caller so slow TTS never enters the
    reconciliation loop. Returns a DedicationSynthesisOutcome -- SYNTHESIZED
    only when this request wins the CAS; every other outcome remains local
    to this request and is retried next cycle. Callers (in particular
    generate_dedication_intros.py's per-run attempt cap) must branch on the
    returned outcome explicitly, never on truthiness -- see
    DedicationSynthesisOutcome's own docstring for why POLICY_SUPPRESSED
    must never be counted the same as a real attempt.
    """
    try:
        track = req.track  # Stable request FK, not mutable log_item.track.
        cfg = WebRequestConfig.load()
        text = build_dedication_intro_text(
            track, req.requester_name, req.dedication_message, cfg
        )
        final_path = DEDICATION_ROOT / f"request-{req.id}.flac"
        # external_request_id is opaque external data and is never a path.

        if cfg.dedication_tts_voice_id is None:
            raise TTSConfigurationError(
                "WebRequestConfig.dedication_tts_voice is not set -- dedication intros have "
                "no other way to resolve a voice. The legacy direct-Kokoro fallback this used "
                "to run was retired in r0029 and no longer exists. Select a Dedication TTS "
                "Voice in Django Admin (Web Requests configuration) to enable dedication intros."
            )

        # Web Requests still owns all feature meaning. The renderer receives
        # the configured logical station voice and deterministic local-pk path,
        # plus metadata intentionally mirroring the requested song.
        rendered = render_announcement(
            SpeechSpliceAnnouncement(
                text=text,
                logical_voice=cfg.dedication_tts_voice.name,
                destination=final_path,
                timeout_seconds=cfg.dedication_tts_timeout_seconds,
                metadata=AnnouncementTrackMetadata(
                    title=track.title,
                    artist=track.artist,
                    category_code="Dedications",
                    ready2air=True,
                ),
                # Level is already on target (a native mono intro plays about -16 LUFS once the pipeline duplicates
                # it into both channels); the safeguard is peaks only: a -1.5 dBFS limiter and no gain change.
                peak_ceiling=DEDICATION_PEAK_CEILING,
            )
        )
        intro_track = rendered.track
        if intro_track is None:  # Defensive: this mode always creates a Track.
            raise RuntimeError("Speech Splice renderer returned no Track")

        with transaction.atomic():
            # Serialize the final attachment against the engine's playback
            # claim. A related-field predicate alone is only an MVCC snapshot
            # and could still see NULL while an uncommitted claim owns the
            # LogItem row.
            locked_item = None
            if req.log_item_id is not None:
                locked_item = (
                    LogItem.objects.select_for_update(of=("self",))
                    .only("id", "playback_claimed_at", "played_at")
                    .filter(id=req.log_item_id)
                    .first()
                )
            if (
                locked_item is None
                or locked_item.playback_claimed_at is not None
                or locked_item.played_at is not None
            ):
                updated = 0
            else:
                updated = SongRequest.objects.filter(
                    id=req.id,
                    status="scheduled",
                    track_id=req.track_id,
                    log_item_id=locked_item.id,
                    intro_track__isnull=True,
                ).update(intro_track=intro_track)

        if not updated:
            # Request state changed during rendering or another caller already
            # attached the deterministic Track. Ownership decisions stay here:
            # preserve anything referenced by a request or an aired/spliced log.
            still_referenced = (
                SongRequest.objects.filter(intro_track=intro_track).exists()
                or LogItem.objects.filter(track=intro_track).exists()
            )
            if not still_referenced:
                from library.services.track_deletion import delete_track

                # This process rendered final_path moments ago and owns it (advisory-locked per request).
                cleanup = delete_track(intro_track, remove_source=True, source_grace=False)
                if cleanup.status == "failed":
                    print(
                        f"  Dedication intro Track was deleted, but source file {final_path} "
                        f"could not be removed: {cleanup.error}"
                    )
            return DedicationSynthesisOutcome.FAILED
        if rendered.analysis_attempted and not rendered.analysis_succeeded:
            print(
                f"  Dedication waveform generation failed for request {req.id} "
                f"(non-fatal): {rendered.analysis_error or 'analysis did not complete'}"
            )

        return DedicationSynthesisOutcome.SYNTHESIZED
    except DedicationTextPolicyError as exc:
        # A deterministic template misconfiguration or an over-length
        # listener/track script -- NOT a transient synthesis failure.
        # The check that raised this runs entirely in-process before
        # any shared-TTS/ffmpeg work begins, so retrying every command
        # cycle (nothing here ever attaches a Track or touches the
        # request's scheduling/fulfillment) costs essentially nothing,
        # unlike a real synthesis attempt -- see dedication_text.py's
        # DedicationTextPolicyError docstring. Diagnostics are
        # throttled (_report_policy_suppression_if_due), not emitted
        # every single cycle, since this condition can persist for
        # hours while the song still airs normally.
        print(
            f"  Dedication intro suppressed for request {req.id} "
            f"(text policy, non-fatal): {exc}"
        )
        _report_policy_suppression_if_due(req, exc)
        return DedicationSynthesisOutcome.POLICY_SUPPRESSED
    except Exception as exc:
        print(
            f"  Dedication intro synthesis failed for request {req.id} "
            f"(non-fatal, retried next cycle): {exc}"
        )
        emit_event(
            category="webrequests",
            level="warning",
            title="Dedication intro synthesis failed",
            detail={"request_id": req.external_request_id, "error": str(exc)},
            dedupe_key=f"webrequests|dedication-synth-failed|{req.id}",
        )
        return DedicationSynthesisOutcome.FAILED
