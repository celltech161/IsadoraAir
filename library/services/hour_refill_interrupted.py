"""Roadmap 2.27 -- hour-refill evidence for a song abandoned by restart
recovery. Reads the existing play records; the only thing it writes is one
HourRefillCause. See docs/roadmap/2_27_GENERAL_AVAILABILITY.md section 3."""
from __future__ import annotations

from django.db import transaction
from django.utils import timezone

from library.services.hour_refill_causality import (
    CAUSE_INTERRUPTED_PLAYBACK, PHASE_POST_AIR, _effective, _emit_capture_failure, _ms, _occurrence_problem,
    scheduled_occurrence,
)

INTERRUPTED_PLAYBACK_REASON = "process_interrupted"      # PlayEventSegment.termination_reason of a crash


def record_interrupted_playback(*, active_log, resume_item_id, preserved_item_ids):
    """Called once by PlaybackEngine.start(), after the interrupted-play
    accounting is reconciled and before the first deck is created. Records
    the scheduled song the previous process was playing when it died, if it
    belongs to the recovered hour and is neither resumed nor still queued.

    The evidence is the existing play record: only a process that died
    without closing its decks leaves the NEWEST PlayEvent's latest segment
    interrupted. An orderly stop closes it, and anything that has aired since
    is a newer PlayEvent, so neither an ordinary restart nor an older
    interruption is ever a cause. The PlayEvent identifies the occurrence, so
    repeated recoveries of it collapse.

    Never raises; a failure rolls back only its own savepoint and playback
    recovery continues. Returns True only if a row was written."""
    try:
        with transaction.atomic():
            fields = _prepare_interrupted_playback(active_log, resume_item_id, preserved_item_ids)
            if fields is None:
                return False
            from library.models import HourRefillCause

            if HourRefillCause.objects.filter(source_key=fields["source_key"]).exists():
                return False
            HourRefillCause.objects.create(**fields)
        print(f"  Hour-refill cause recorded: interrupted log_item {fields['log_item_id_snapshot']} was not "
              f"resumed ({fields['observed_shortening_seconds']:.1f}s unplayed)")
        return True
    except Exception as exc:  # noqa: BLE001 -- evidence must never block recovery
        error = type(exc).__name__
        try:
            print(f"  Hour-refill cause capture failed (non-fatal, playback recovery continues): {error}")
            _emit_capture_failure({"cause_type": CAUSE_INTERRUPTED_PLAYBACK, "error": error})
        except Exception:  # noqa: BLE001
            pass
        return False


def _prepare_interrupted_playback(active_log, resume_item_id, preserved_item_ids):
    """HourRefillCause column values, or None when nothing was abandoned."""
    from library.models import HourRefillPolicy, LogItem, PlayEvent

    if active_log is None or not HourRefillPolicy.captures_interrupted_playback():
        return None
    # By id (creation order): the clock may have jumped across a power loss.
    event = PlayEvent.objects.order_by("-id").first()
    if event is None or event.log_item_id_snapshot is None:
        return None
    segment = event.duration_segments.order_by("-id").first()
    if (segment is None or segment.evidence_state != "interrupted"
            or segment.termination_reason != INTERRUPTED_PLAYBACK_REASON):
        return None
    item_id = event.log_item_id_snapshot
    if item_id == resume_item_id or item_id in preserved_item_ids:
        return None
    item = (LogItem.objects.select_related("playlist_log", "track", "category__kind")
            .filter(pk=item_id, playlist_log_id=active_log.id, track_id=event.track_id).first())
    if item is None:
        return None
    occ = scheduled_occurrence(item)
    if _occurrence_problem(occ):
        return None
    # Audio confirmed on air, not the outage: at most one checkpoint interval
    # behind the true position. Diagnostic; the projection owns the deficit.
    played = max(0.0, float(event.duration_played_seconds or 0.0))
    lost = _ms(_effective(occ) - played)
    if lost <= 0:
        return None
    return dict(
        source_key=f"{CAUSE_INTERRUPTED_PLAYBACK}:li{occ.log_item_id}:pe{event.id}",
        cause_type=CAUSE_INTERRUPTED_PLAYBACK,
        occurred_at=timezone.now(),
        playlist_log_id_snapshot=occ.playlist_log_id,
        log_date=occ.log_date,
        log_hour=occ.log_hour,
        log_item_id_snapshot=occ.log_item_id,
        log_item_position=occ.position,
        scheduled_category_id_snapshot=occ.category_id,
        scheduled_category_code=occ.category_code,
        scheduled_category_kind_code=occ.kind_code,
        original_track_id_snapshot=occ.track_id,
        original_track_title=occ.track_title,
        original_track_artist=occ.track_artist,
        original_effective_airtime_seconds=_effective(occ),
        observed_shortening_seconds=lost,
        failure_phase=PHASE_POST_AIR,
        failure_reason=INTERRUPTED_PLAYBACK_REASON,
        failure_position_seconds=_ms((occ.cue_in_seconds or 0.0) + played),
    )
