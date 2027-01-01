import bisect
import math
import random
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date as _date, datetime, time, timedelta
from time import monotonic

from django.db import connection, transaction
from django.db.models import Count, Q
from django.db.models.expressions import RawSQL
from django.utils import timezone

from monitoring.models import emit_event

from library.models import (
    Category,
    Holiday,
    LogFillConfig,
    LogItem,
    PlaylistLog,
    RecencyConfig,
    ScheduleBlock,
    ScheduleProfileState,
    Track,
)
from library.services import media_holds, new_music, rotation_policy
from library.services.related_artists import track_identity_keys
from library.services.schedule_resolution import resolve_schedule_segments


class TrackIdentityCache:
    """Per-build cache of track_id -> frozenset(identity keys) --
    normalized primary artist name plus every normalized related-artist
    entry (see related_artists.track_identity_keys). Exists so repeated
    pick_track() calls against the same pool within one build (multiple
    slots of the same category in one hour's rotation, or
    fill_remaining_hour's own loop) load that pool's artist/
    related_artists data ONCE instead of once per call -- the N+1
    pattern this whole cache exists to avoid.

    Keyed by an opaque `pool_key` the caller chooses -- a plain
    category pool uses ("category", category_id); a holiday-injection
    pool (see _music_holiday_pool) uses ("holiday", <sorted holiday
    codes tuple>), since the underlying queryset object's own identity
    changes on every call even for the same holiday-code combination.
    NOT keyed by the queryset itself for that reason.

    Deliberately build-scoped, never a module-global: one instance is
    created per build_hour_log/fill_remaining_hour/preview_hour_log
    call and threaded through every pick_track() call in that build.
    A module-global would leak stale pool data across builds and,
    under gunicorn's worker process reuse, across unrelated requests."""

    def __init__(self):
        self._pools = {}

    def _load_pool(self, pool_key, base_qs):
        if pool_key not in self._pools:
            rows = base_qs.values_list("id", "artist__name", "related_artists")
            self._pools[pool_key] = {
                track_id: track_identity_keys(artist_name, related)
                for track_id, artist_name, related in rows
            }
        return self._pools[pool_key]

    def conflicting_track_ids(self, pool_key, base_qs, banned_identity_keys):
        """Track ids within the pool (loaded/cached under `pool_key`
        from `base_qs`, the UNNARROWED category/holiday pool -- not
        whatever partially-excluded queryset a caller happens to be
        mid-build with) whose identity set intersects
        `banned_identity_keys`. Empty banned set short-circuits to
        avoid loading the pool at all when nothing is excluded."""
        if not banned_identity_keys:
            return set()
        pool = self._load_pool(pool_key, base_qs)
        return {tid for tid, keys in pool.items() if keys & banned_identity_keys}


def _active_holidays_at(target_datetime):
    """Return Holidays currently in their ramp window for target_datetime.

    Handles year wrap by checking last-year, this-year, and next-year
    candidate dates -- Christmas with ramp_out_days=7 is still active on
    Jan 1 (7 days after Dec 25 of the previous calendar year), and
    should be. New Year's on Jan 1 with ramp_in_days=7 is active on
    Dec 25 of the previous year (7 days before Jan 1 of the next).
    """
    target_date = target_datetime.date() if hasattr(target_datetime, 'date') else target_datetime
    active = []
    for h in Holiday.objects.all():
        for year_offset in (-1, 0, 1):
            try:
                cand = _date(target_date.year + year_offset, h.month, h.day)
            except ValueError:
                # Feb 29 on a non-leap year -- rare; skip. If a station
                # ever configures a leap-day holiday, they can set an
                # explicit occurrence per year via specific_date on a
                # ScheduleBlock instead, or bump to Mar 1 in the model.
                continue
            if cand - timedelta(days=h.ramp_in_days) <= target_date <= cand + timedelta(days=h.ramp_out_days):
                active.append(h)
                break
    return active


def _holiday_boost_expr(active_holiday_codes):
    """Return a (sql_snippet, params) pair that resolves to the MAX
    max_weight_boost across a track's active-holiday tags -- 0 if the
    track isn't tagged with any active holiday. Injected into
    _weighted_order's RawSQL so tracks tagged with a currently-ramping
    holiday sort proportionally more likely to come up. Empty active
    list returns ("0", []) so the caller can splice in a bare zero."""
    if not active_holiday_codes:
        return "0", []
    # Holiday.pk is `code` (CharField), so the M2M through-table's
    # holiday_id column stores code strings, not integer ids.
    subq = (
        "COALESCE(("
        "  SELECT MAX(h.max_weight_boost) "
        "  FROM library_holiday h "
        "  INNER JOIN library_track_holidays th ON th.holiday_id = h.code "
        "  WHERE th.track_id = library_track.id "
        "  AND h.code = ANY(%s)"
        "), 0)"
    )
    return subq, [list(active_holiday_codes)]


def _holiday_daily_share(holiday, target_date):
    """Linear-tent ramp share for a Holiday on `target_date`. 0 at the
    ramp-window edges, `Holiday.max_share` at peak, linearly
    interpolated between. Returns 0 outside the ramp window entirely.

    max_share is thus the PEAK-DAY station-wide fraction of music-kind
    picks that should come from this holiday. Setting max_share=0.6
    for Christmas with ramp_in_days=30 gives a smooth curve from ~2%
    at day 1 of the ramp to 60% at Dec 25 back down to 0 at
    ramp-end -- "occasional at the edges, mostly on peak day," which
    is the user's stated mental model.

    Same year-wrap handling as _active_holidays_at."""
    for year_offset in (-1, 0, 1):
        try:
            peak = _date(target_date.year + year_offset, holiday.month, holiday.day)
        except ValueError:
            continue
        ramp_start = peak - timedelta(days=holiday.ramp_in_days)
        ramp_end = peak + timedelta(days=holiday.ramp_out_days)
        if not (ramp_start <= target_date <= ramp_end):
            continue
        if target_date <= peak:
            distance = (peak - target_date).days
            denom = max(1, holiday.ramp_in_days)
        else:
            distance = (target_date - peak).days
            denom = max(1, holiday.ramp_out_days)
        fraction = 1.0 - distance / denom
        return float(holiday.max_share) * fraction
    return 0.0


def _music_holiday_pool(chosen_holiday_codes, target_datetime):
    """Station-wide pool for a "this-slot-is-a-holiday-slot" pick:
    ready2air tracks tagged with any of the given holiday codes AND
    filed under at least one music-kind Category (via primary or
    additional_categories). Deliberately doesn't respect the SLOT's
    specific category -- the whole point of the injection is that a
    50's Rock slot on Christmas Day is fine playing a Christmas song
    filed under 60's Rock or Country Classics.

    Music-kind gate prevents holiday-tagged imaging/spot/talk/
    syndicated content from being pulled into music slots -- a
    "Merry Christmas from KOGR" imaging cut tagged with Christmas
    stays in its own imaging slots, doesn't cross-inject into
    50's Rock."""
    if not chosen_holiday_codes:
        return Track.objects.none()
    qs = Track.objects.filter(
        pk__in=Track.holidays.through.objects.filter(holiday_id__in=list(chosen_holiday_codes)).values("track_id"),
        ready2air=True,
    ).filter(
        Q(category__kind__code="music")
        | Q(pk__in=Track.additional_categories.through.objects.filter(category__kind__code="music").values("track_id"))
    )
    if target_datetime is not None:
        slot = target_datetime.weekday() * 24 + target_datetime.hour
        qs = qs.exclude(blocked_slots__contains=[slot])
    return media_holds.without_held(qs)


def get_active_schedule_profile():
    """The ScheduleProfile used for NEW schedule resolution right now
    (ScheduleProfileState.active_profile). One indexed query. Callers that
    perform a multi-step operation (a log build, an API request) must call
    this ONCE at their boundary and pass the resulting profile down, never
    re-read it per step."""
    return ScheduleProfileState.get_active_profile()


def resolve_schedule_block(target_date, hour, profile=None):
    """Find the ScheduleBlock that applies to a given date+hour WITHIN ONE
    PROFILE: that profile's specific_date match, else that profile's
    recurring day_of_week match, else None. It never falls through to
    another profile, and a specific-date block in one profile never affects
    another. `profile` is a concrete ScheduleProfile; omitted, the active
    profile is used (compatibility for callers that only ask "is this hour
    scheduled?" and do not build)."""
    if profile is None:
        profile = get_active_schedule_profile()
    t = time(hour, 0)
    in_profile = (
        ScheduleBlock.objects
        .filter(profile=profile, start_time=t)
        .select_related("rotation", "playlist")
    )

    block = in_profile.filter(specific_date=target_date).first()
    if block:
        return block

    return in_profile.filter(day_of_week=target_date.weekday(), specific_date__isnull=True).first()


def _tracks_for_category(category, target_datetime=None):
    """Tracks eligible for this category's rotation -- either filed here
    as their primary category, or tagged via additional_categories (e.g.
    a blues-rock song filed under Blues that should also play in Rock).
    Each Track comes exactly once, without a join that would repeat it:
    see _weighted_order.

    target_datetime, when given, also excludes tracks blocked for that
    exact hour x day-of-week slot (Track.blocked_slots). This is a hard
    constraint just like ready2air -- callers that just need overall
    category size (e.g. get_separation's proportional recency scaling)
    should leave target_datetime unset, since "how big is this category"
    shouldn't shrink depending on what hour it's evaluated at."""
    qs = Track.objects.filter(
        Q(category=category)
        | Q(pk__in=Track.additional_categories.through.objects.filter(category=category).values("track_id")),
        ready2air=True,
    )
    if target_datetime is not None:
        slot = target_datetime.weekday() * 24 + target_datetime.hour
        qs = qs.exclude(blocked_slots__contains=[slot])
    return media_holds.without_held(qs)


def get_separation(category, recency_cfg):
    artist_sep = category.artist_separation
    if artist_sep is None:
        artist_sep = recency_cfg.artist_separation

    title_sep = category.title_separation
    if title_sep is None:
        title_sep = recency_cfg.title_separation

    if category.recency_mode == "proportional":
        cat_count = _tracks_for_category(category).count()
        if cat_count > 0:
            scale = min(cat_count / 500.0, 1.0)
            artist_sep = artist_sep * scale
            title_sep = title_sep * scale

    return artist_sep, title_sep


def get_recent_exclusions(target_datetime, artist_sep_hours, title_sep_hours,
                          already_picked_tracks, already_picked_identity_keys):
    """`already_picked_identity_keys` is a set of normalized identity
    keys (see related_artists.track_identity_keys) -- NOT artist ids.
    Using identity keys instead of Track.artist_id here (and
    throughout this module) is what makes a related-artist entry
    actually participate in separation: two tracks conflict whenever
    their identity sets intersect, which artist_id equality alone
    can't express (see log_builder's related_artists integration
    notes below pick_track)."""
    exclude_track_ids = set(t.id for t in already_picked_tracks)
    exclude_identity_keys = set(already_picked_identity_keys)

    max_lookback = max(artist_sep_hours, title_sep_hours)
    if max_lookback <= 0:
        return exclude_track_ids, exclude_identity_keys

    cutoff = target_datetime - timedelta(hours=max_lookback)

    # played_at__isnull=False: only items that actually aired count as
    # "played" for recency-window purposes. LogItems that were picked
    # into an hour's log but never reached authoritative real output
    # (e.g. the hour
    # rolled over first) DON'T contribute to the exclusion set --
    # otherwise a track we NEVER PLAYED would still block itself from
    # being re-picked in the next hour or two, which is exactly the
    # opposite of what recency separation is supposed to do.
    # playback_claimed_at deliberately does not participate: a claimed
    # in-preroll/failed deck has not aired and must not count for recency.
    recent_items = (
        LogItem.objects
        .filter(
            scheduled_time__gte=cutoff, scheduled_time__lt=target_datetime,
            played_at__isnull=False,
        )
        .select_related("track", "track__artist")
    )

    artist_cutoff = target_datetime - timedelta(hours=artist_sep_hours)
    title_cutoff = target_datetime - timedelta(hours=title_sep_hours)

    for item in recent_items:
        if not item.track_id:
            # track was deleted after this LogItem aired (e.g. a library
            # cleanup) -- nothing left to exclude by track/identity.
            continue
        if item.scheduled_time >= title_cutoff:
            exclude_track_ids.add(item.track_id)
        if item.scheduled_time >= artist_cutoff:
            # track/track__artist are already select_related above --
            # no extra query per item.
            exclude_identity_keys |= track_identity_keys(
                item.track.artist.name if item.track.artist_id else None,
                item.track.related_artists,
            )

    return exclude_track_ids, exclude_identity_keys


# Historical single-tier fit threshold -- superseded by
# EXACT_FIT_THRESHOLD_SECONDS (see below pick_track's fit_mode
# computation) as of the 1.1 spec's three-mode split. Left defined
# (unreferenced) rather than removed, in case anything external still
# imports it.
DURATION_FIT_THRESHOLD = 480  # start fitting when < 8 minutes remain
DURATION_FIT_MARGIN = 30     # acceptable overshoot in seconds, both single-track and pair modes

# Nominal hour length in seconds -- the default target_duration_seconds
# for every build path. Admin rebuild/preview always use this default;
# the engine's own auto-build can pass a shorter computed target when it
# knows (via clock-drift recovery, see engine.py) that the upcoming hour
# will actually start late. Never longer than this -- see
# MAX_CLOCK_RECOVERY_SECONDS in engine.py for the one-way-only rationale.
NOMINAL_HOUR_SECONDS = 3600

#: The Monitoring event of an hour with slots that stayed empty.
ATTENTION_TITLE = "Hour log selection needs attention"


def _effective_weight_sql(active_holiday_codes=None, policy=None, promoted=()):
    """``(expression, params)``: a Track's effective weight (rotation_policy has the formula), with the boost of the holidays
    that are in their ramp now."""
    boost_expr, boost_params = _holiday_boost_expr(active_holiday_codes)
    return rotation_policy.weight_sql(policy or rotation_policy.DEFAULT, boost_expr, boost_params, promoted)


def compute_effective_weight(rotation_weight, holiday_boost, last_played_at, now=None, policy=None, promoted=False):
    """The same number in Python, for the modes that also look at a Track's length. Never uses play_count: only the weight, the
    time since it last played, and new-music promotion count."""
    return rotation_policy.weight(policy or rotation_policy.DEFAULT, rotation_weight, holiday_boost, last_played_at,
                                  now=now or timezone.now(), promoted=promoted)


def _weighted_order(qs, active_holiday_codes=None, policy=None, promoted=()):
    """Random order weighted by _effective_weight_sql.

    `-LN(RANDOM()) / weight` is the standard SQL-side trick for weighted
    sampling without materializing/shuffling anything -- same query cost
    as the plain `order_by("?")` it replaces. ``qs`` must give each Track
    once WITHOUT DISTINCT: the random key would make every duplicate row
    distinct, and each another chance to win."""
    weight_sql, weight_params = _effective_weight_sql(active_holiday_codes, policy or rotation_policy.load(), promoted)
    return qs.order_by(RawSQL(f"-LN(RANDOM()) / ({weight_sql})", weight_params))


def _effective_airtime(next_start, duration, cue_in):
    """Shared arithmetic core for effective_airtime_seconds -- pulled out
    as a pure function of raw scalar values (not a Track/FitCandidate
    object) so _extract_fit_candidates, which deliberately reads raw
    columns via .values_list() rather than materializing full Track
    rows (see its own docstring -- avoiding an N+1 there is the whole
    point), can compute the IDENTICAL number as every call site that
    does have a real track object, instead of a parallel, driftable
    copy of the same formula. effective_airtime_seconds() below is the
    one-object-argument convenience wrapper every other caller should
    use.

    1.1 second-pass correction (listener-audible-start semantics):
    confirmed by a full engine trace that a fresh deck is NEVER seeked
    to cue_in_seconds on a normal start -- _create_deck plays every
    track from real file position 0, and _get_deck_position measures
    elapsed time from that same position-0 reference, not from
    cue_in. A track's own audible content therefore only begins
    cue_in_seconds AFTER its deck was created. Stacking successive
    tracks' spans end-to-end (which is what every accumulation loop in
    this module does) means the correct per-track contribution is the
    span from THIS track's own audible start to the NEXT track's
    audible start -- and working through the crossfade trigger's own
    math (_poll_position: trigger_point = next_start_current -
    cue_in_next, engine.py) shows that span collapses to exactly
    `next_start_seconds - cue_in_seconds` of the SAME track, in the
    ordinary (unclamped) case. See effective_airtime_seconds's
    docstring for the one case this does NOT capture (the engine's
    10-second trigger-point clamp, which needs the NEXT track's own
    cue_in and is out of scope for a single-track helper).

    Explicit `is not None` checks throughout -- next_start_seconds is
    nullable with no default, so an explicit 0.0 (a deliberately
    near-instant crossfade point, e.g. a very short sweeper/ID) is a
    real, meaningful value and must not be silently replaced by
    duration_seconds the way a bare `or` chain would. cue_in_seconds is
    never None at the DB level (default=0, not nullable) but is
    defended the same way for robustness against any caller passing a
    lightweight stand-in that doesn't enforce that constraint (e.g. a
    test fixture)."""
    if next_start is not None:
        end_point = next_start
    elif duration is not None:
        end_point = duration
    else:
        return 0.0
    cue_in = cue_in if cue_in is not None else 0.0
    return max(0.0, end_point - cue_in)


def effective_airtime_details(track):
    """``(seconds, basis)`` for presentation: the same figure as effective_airtime_seconds and how it was
    derived -- ``"markers"`` (next_start minus cue_in), ``"duration"`` (no next_start marker: the file length
    minus cue_in, the fallback scheduling also uses) or ``"unknown"`` (neither is set; seconds is None, never a
    silent zero)."""
    if track.next_start_seconds is not None:
        basis = "markers"
    elif track.duration_seconds is not None:
        basis = "duration"
    else:
        return None, "unknown"
    return round(effective_airtime_seconds(track), 1), basis


def effective_airtime_seconds(track):
    """THE authoritative definition of a track's listener-facing
    broadcast-clock contribution -- how much wall-clock time separates
    this track's own audible start from the next track's audible
    start, in the ordinary (unclamped) crossfade case. Every place in
    this module that means "how much of the hour does this track
    consume" must route through this function (or _effective_airtime,
    its raw-values equivalent used only by _extract_fit_candidates)
    rather than reading next_start_seconds/duration_seconds directly,
    so scheduling math can never silently drift between build modes
    again. See _effective_airtime's docstring for the full derivation
    and the one known gap (the engine's 10-second clamp; see
    test_log_builder_selection.py's documented clamp-limitation test).

    Deliberately NOT used for engine.py's own position/trigger
    comparisons -- next_start_seconds alone remains correct there,
    since those compare two values already expressed in the same
    absolute-file-position coordinate frame. This function is only for
    scheduling/accounting math that represents elapsed broadcast
    timeline (log_builder's own accumulation, remaining-runway, and
    fit/landing calculations)."""
    return _effective_airtime(track.next_start_seconds, track.duration_seconds, track.cue_in_seconds)


@dataclass(frozen=True)
class FitCandidate:
    """Lightweight, DB-independent stand-in for a Track during exact-fit/
    pair-planning scoring -- so scoring a whole pool never touches a
    real Track/Artist row per candidate (no N+1), only after a winner is
    chosen. `identity_keys` is the same normalized frozenset
    related_artists.track_identity_keys returns. `duration_seconds` is
    actually effective airtime (see effective_airtime_seconds) despite
    the field's name -- kept as-is to avoid a churny rename across
    every pair/exact-fit scoring function that already reads it."""
    track_id: int
    identity_keys: frozenset
    duration_seconds: float
    effective_weight: float


def _extract_fit_candidates(qs, active_holiday_codes=None, policy=None):
    """Full-pool extraction (1.1 spec) -- every eligible track in `qs`
    becomes a FitCandidate, in ONE query (annotated with the same
    holiday-boost subquery _weighted_order uses), no top-200
    truncation and no N+1s. Replaces the historical top-200 weighted-
    random pre-slice that used to feed _pick_best_fit; full-pool
    extraction is what lets exact-fit mode actually find the best
    duration match instead of only searching whatever 200 rows a
    random SQL-side draw happened to surface.

    New music has no preference here (roadmap 2.8-A): where the length of a
    Track decides, promotion must not pull the hour away from its landing,
    nor can both Tracks of a pair then take the share that is left for one."""
    boost_expr, boost_params = _holiday_boost_expr(active_holiday_codes)
    rows = qs.annotate(_fit_holiday_boost=RawSQL(boost_expr, boost_params)).values_list(
        "id", "next_start_seconds", "duration_seconds", "cue_in_seconds", "rotation_weight",
        "last_played_at", "artist__name", "related_artists", "_fit_holiday_boost",
    )
    now = timezone.now()
    policy = policy or rotation_policy.load()
    candidates = []
    for track_id, next_start, duration, cue_in, rotation_weight, last_played_at, artist_name, related_artists, holiday_boost in rows:
        candidates.append(FitCandidate(
            track_id=track_id,
            identity_keys=track_identity_keys(artist_name, related_artists),
            duration_seconds=_effective_airtime(next_start, duration, cue_in),
            effective_weight=compute_effective_weight(rotation_weight, holiday_boost or 0, last_played_at, now=now,
                                                      policy=policy),
        ))
    return candidates


# How many of the closest-duration candidates compete via weighted-random
# choice in exact-fit mode -- mirrors the historical top-200-then-best-5
# behavior's "best 5" width, just now drawn from the full pool and
# weighted by effective_weight instead of picked uniformly.
FIT_NEAR_MATCH_COUNT = 5


def _weighted_choice_by(items, weight_fn):
    """Weighted-random choice over `items` using weight_fn(item) as each
    item's relative probability. Falls back to a uniform choice if every
    weight is non-positive (shouldn't happen given compute_effective_
    weight's >=1 floor, but never crash on it)."""
    weights = [max(0.0, weight_fn(item)) for item in items]
    if sum(weights) <= 0:
        return random.choice(items)
    return random.choices(items, weights=weights, k=1)[0]


def _pick_best_fit(qs, remaining_seconds, active_holiday_codes=None, max_overshoot_seconds=DURATION_FIT_MARGIN,
                   policy=None):
    """Exact-fit selection (1.1 spec): from the FULL pool of eligible
    tracks (no top-200 truncation), weighted-random choice among the
    FIT_NEAR_MATCH_COUNT closest-duration candidates that don't
    overshoot `remaining_seconds` by more than DURATION_FIT_MARGIN.
    Weighting by effective_weight here is an intentional improvement
    over the historical uniform-random-among-best-5 behavior: rotation_
    weight/dormancy now matter even in fit mode, not just in normal
    weighted-random mode.

    Second-pass correction: if NOTHING clears the overshoot margin,
    this now returns None (graceful stop) instead of the original
    draft's behavior of force-picking the closest-of-everything
    regardless of how badly it overshoots. That original "dead air is
    worse than a duration mismatch" reasoning doesn't hold for THIS
    mode: exact-fit only engages when remaining_seconds is already
    small (near a real wall-clock boundary, live-fill or the tail of a
    build), so forcing e.g. a 7-minute track into a 2-minute gap
    doesn't avoid dead air, it just knowingly creates a large,
    undisclosed top-of-hour overrun -- exactly what clock-drift
    recovery exists to avoid causing in the first place. Callers
    (pick_track's loosening ladder, _build_from_rotation,
    fill_remaining_hour) already treat None gracefully -- loosen
    further, skip the slot, or stop the fill loop -- so this is a safe,
    already-supported return value, not a new failure mode.

    `max_overshoot_seconds` is DURATION_FIT_MARGIN for every scheduler
    path; only the engine's end-of-hour closing fill passes 0 (see
    fill_remaining_hour's `closing_fill`)."""
    candidates = _extract_fit_candidates(qs, active_holiday_codes=active_holiday_codes, policy=policy)
    if not candidates:
        return None

    scored = [(abs(remaining_seconds - c.duration_seconds), c) for c in candidates]
    within_margin = [(diff, c) for diff, c in scored if remaining_seconds - c.duration_seconds >= -max_overshoot_seconds]
    if not within_margin:
        return None
    within_margin.sort(key=lambda pair: pair[0])
    finalists = [c for _, c in within_margin[:FIT_NEAR_MATCH_COUNT]]

    chosen = _weighted_choice_by(finalists, lambda c: c.effective_weight)
    return Track.objects.get(id=chosen.track_id)


# Selection-mode thresholds (1.1 spec) -- defaults, not sacred values;
# tune per station preference. Landing mode (two-slot matched-pair
# planning) engages when MORE than EXACT_FIT_THRESHOLD_SECONDS but no
# more than PAIR_LANDING_THRESHOLD_SECONDS remain; exact-fit (full-pool
# single-track fitting) engages at or below EXACT_FIT_THRESHOLD_SECONDS,
# or whenever only one slot remains (a pair is structurally impossible
# with one slot). Above PAIR_LANDING_THRESHOLD_SECONDS, normal
# (unmodified) sequential weighted-random picking continues.
PAIR_LANDING_THRESHOLD_SECONDS = 720  # ~12 minutes
EXACT_FIT_THRESHOLD_SECONDS = 360     # ~6 minutes

# How many duration-adjacent candidates from the SECOND pool get examined
# per candidate from the first pool during the bisect search below.
PAIR_DURATION_NEIGHBORS = 8
# Cap on retained scored pairs before the final weighted-random choice
# (spec's suggested range is 25-100 finalists; 50 sits in the middle).
PAIR_FINALIST_LIMIT = 50
# Soft wall-clock ceiling on the pair search itself (not a CI timing
# assertion -- see the benchmark command for that). Protects against a
# pathologically large pool without needing a hard candidate-count cap.
PAIR_SOLVER_BUDGET_MS = 500
# landing_quality = 1 / (1 + landing_error / this) -- larger values make
# landing_quality decay more gently with distance from a perfect fit.
PAIR_LANDING_QUALITY_DIVISOR = 15.0


@dataclass(frozen=True)
class PairResult:
    """A single scored two-track landing candidate. Exposed (not just
    used internally) so SelectionDiagnostics can report the winning
    pair's landing_error/pair_score for operator visibility."""
    candidate_a: FitCandidate
    candidate_b: FitCandidate
    pair_score: float
    landing_error: float


def _pair_valid(a, b):
    """A pair is invalid if it's literally the same track twice, or if
    the two tracks mutually conflict via related-artist identity keys.
    Both invariants matter here even though sequential per-slot hard-
    exclusion (which normally prevents these) doesn't apply -- the two
    tracks in a pair are chosen JOINTLY, neither one first."""
    if a.track_id == b.track_id:
        return False
    if a.identity_keys & b.identity_keys:
        return False
    return True


def _score_pair(a, b, remaining_seconds):
    """pair_score = effective_weight_a * effective_weight_b *
    landing_quality (the 1.1 spec's formula).

    Second-pass review corrected an earlier draft here: that draft
    multiplied in a fourth "remainder_quality" factor defined as a
    duration-BALANCE measure (penalizing a lopsided split like 7:00 +
    3:00 relative to 5:00 + 5:00 at the same combined duration). On
    review that wasn't the intended concept and had no basis --
    there's no requirement that matched songs be similar in length,
    and landing_quality already expresses everything presently
    available about whether a pair is a good choice (how close its
    combined duration lands to the remaining runway). A separate
    "is the remainder usefully fillable" signal would be redundant
    with landing_quality (a large landing_error already means a large,
    poorly-absorbed remainder either way), so it's removed rather than
    redefined -- three factors, matching the spec's own formula."""
    total_duration = a.duration_seconds + b.duration_seconds
    landing_error = abs(remaining_seconds - total_duration)
    landing_quality = 1.0 / (1.0 + landing_error / PAIR_LANDING_QUALITY_DIVISOR)
    pair_score = a.effective_weight * b.effective_weight * landing_quality
    return PairResult(candidate_a=a, candidate_b=b, pair_score=pair_score, landing_error=landing_error)


def find_matched_pair(candidates_a, candidates_b, remaining_seconds, rng=None):
    """Duration-indexed bisect search (1.1 spec) for a two-track
    "landing" pair whose combined duration lands close to
    `remaining_seconds` -- explicitly NOT a Cartesian product (that
    would be O(M*N), and the spec calls this out by name as the thing
    to avoid). Sorts pool B once by duration (O(N log N)), then for
    each candidate in pool A (M items) bisects into pool B's sorted
    durations to find where a perfectly-complementary duration would
    fall and examines only the PAIR_DURATION_NEIGHBORS candidates
    around that point -- O(M log N) for the search itself. Overall
    O(M log N + N log N), matching the spec's target complexity
    (stated there as O(M log M + N log M); the two are the same shape).

    `candidates_a`/`candidates_b` may be the SAME pool object (typical
    case: two consecutive slots of the same category) -- self-pairing
    and mutual related-artist identity conflicts are filtered out
    explicitly (see _pair_valid), since sequential per-slot hard-
    exclusion doesn't apply when both tracks are chosen jointly rather
    than one after the other.

    Retains up to PAIR_FINALIST_LIMIT highest-pair_score valid pairs,
    then makes a WEIGHTED-RANDOM choice among them by pair_score --
    deliberately never deterministically the single closest-landing
    pair (see _score_pair). `rng` accepts a seeded random.Random for
    reproducible tests; defaults to the module-level `random`.

    Bounded by PAIR_SOLVER_BUDGET_MS: if pool sizes are large enough
    that scanning is taking unexpectedly long, stops examining further
    pool-A candidates and proceeds to select among whatever's already
    been collected -- never returns nothing purely because of the
    budget, only because no valid pair existed in what was scanned.

    Returns a PairResult, or None if no valid pair exists (e.g. one
    pool is empty, or degenerate down to nothing but self/identity
    conflicts)."""
    rng = rng if rng is not None else random

    if not candidates_a or not candidates_b:
        return None

    sorted_b = sorted(candidates_b, key=lambda c: c.duration_seconds)
    durations_b = [c.duration_seconds for c in sorted_b]

    scored = []
    deadline = monotonic() + (PAIR_SOLVER_BUDGET_MS / 1000.0)
    half_window = max(1, PAIR_DURATION_NEIGHBORS // 2)

    for i, a in enumerate(candidates_a):
        if i % 200 == 0 and i > 0 and monotonic() > deadline:
            break
        target_b_duration = remaining_seconds - a.duration_seconds
        idx = bisect.bisect_left(durations_b, target_b_duration)
        lo = max(0, idx - half_window)
        hi = min(len(sorted_b), idx + half_window)
        for b in sorted_b[lo:hi]:
            if not _pair_valid(a, b):
                continue
            scored.append(_score_pair(a, b, remaining_seconds))

    if not scored:
        return None

    scored.sort(key=lambda pr: pr.pair_score, reverse=True)
    finalists = scored[:PAIR_FINALIST_LIMIT]

    weights = [max(0.0, pr.pair_score) for pr in finalists]
    if sum(weights) <= 0:
        return rng.choice(finalists)
    return rng.choices(finalists, weights=weights, k=1)[0]


# r0132 end-of-hour lookahead. With at most PAIR_LANDING_THRESHOLD_SECONDS
# left and two or more consecutive category slots ahead (or a landing already
# under way), each slot is filled by ONE weighted pick whose weight is scaled
# by the best landing the rest of the window (at most
# LANDING_LOOKAHEAD_MAX_SLOTS slots, a maximum, not a target) could still
# achieve. LANDING_TOLERANCE_SECONDS absorbs the 2 s duration binning, so
# landings that close count as equally good.
LANDING_LOOKAHEAD_MAX_SLOTS = 4
LANDING_BIN_SECONDS = 2.0
LANDING_TOLERANCE_SECONDS = 5.0
LANDING_OVERRUN_DECAY_SECONDS = 5.0
LANDING_SHORTFALL_DECAY_SECONDS = 10.0


def _landing_quality(runway):
    """Quality in [0, 1] of ending a landing with `runway` seconds unfilled
    (negative = overrun). An overrun beyond DURATION_FIT_MARGIN is never
    acceptable; anything within LANDING_TOLERANCE_SECONDS is perfect."""
    if runway < -DURATION_FIT_MARGIN:
        return 0.0
    miss = abs(runway) - LANDING_TOLERANCE_SECONDS
    if miss <= 0:
        return 1.0
    return math.exp(-miss / (LANDING_OVERRUN_DECAY_SECONDS if runway < 0 else LANDING_SHORTFALL_DECAY_SECONDS))


def _landing_lookahead_table(later_pools, max_runway, deadline=None):
    """Best achievable landing quality for every runway left after the current
    pick, given the candidate pools of the later slots in the window.

    Deliberately a MAXIMUM over completions, not a sum or a count: a track is
    preferred only for whether the hour can still land well after it, never
    for how many ways it can. Recursion over the later slots, right to left:
    runway <= DURATION_FIT_MARGIN ends the landing; otherwise the slot takes
    its best admissible duration (overrun <= DURATION_FIT_MARGIN), or is
    skipped when none is admissible, as the walk itself would; whatever is
    still unfilled after the last window slot is judged as a shortfall. The
    window is a maximum: a landing reached after fewer slots ends there and
    counts exactly as much as one reached later. Durations are
    binned to LANDING_BIN_SECONDS, so the cost is bounded by
    len(later_pools) x runway bins x duration bins whatever the pool size.
    Returns a lookup function, or None if `deadline` (monotonic) passes."""
    margin_bins = int(DURATION_FIT_MARGIN // LANDING_BIN_SECONDS)
    top = int(math.ceil(max(max_runway, 0.0) / LANDING_BIN_SECONDS)) + 1
    span = range(-margin_bins, top + 1)
    landed = [_landing_quality(r * LANDING_BIN_SECONDS) for r in span]
    table = landed
    for pool in reversed(later_pools):
        if deadline is not None and monotonic() > deadline:
            return None
        bins = sorted({max(0, int(round(c.duration_seconds / LANDING_BIN_SECONDS))) for c in pool})
        nxt, table = table, []
        for r in span:
            if r <= margin_bins:
                table.append(landed[r + margin_bins])
                continue
            best = None
            for b in bins:
                if r - b < -margin_bins:
                    break
                value = nxt[r - b + margin_bins]
                if best is None or value > best:
                    best = value
                    if best >= 1.0:
                        break
            table.append(nxt[r + margin_bins] if best is None else best)

    def lookup(runway):
        if runway <= DURATION_FIT_MARGIN:
            return _landing_quality(runway)
        r = min(top, int(round(runway / LANDING_BIN_SECONDS)))
        return table[r + margin_bins]
    return lookup


def _landing_weights(candidates, remaining_seconds, lookup, more_slots_follow=False):
    """(admissible candidates ordered by track_id, selection weights).
    Admissible = overshoot <= DURATION_FIT_MARGIN. Landing is a constraint
    first, then a preference: when some candidate can still land at least
    as well as a DURATION_FIT_MARGIN shortfall, only such candidates are
    eligible, weighted effective_weight x lookup(runway after the pick) --
    so many poor options can never outweigh a few that land. When none can,
    the landing is not yet in reach of the window: plain effective weights
    while later slots follow it (no preference for length), otherwise the
    best effort, effective_weight x lookup."""
    admissible = sorted(
        (c for c in candidates if c.duration_seconds <= remaining_seconds + DURATION_FIT_MARGIN),
        key=lambda c: c.track_id,
    )
    plain = [max(0.0, c.effective_weight) for c in admissible]
    quality = [lookup(remaining_seconds - c.duration_seconds) for c in admissible]
    reach = _landing_quality(DURATION_FIT_MARGIN)
    if max(quality, default=0.0) >= reach:
        weights = [w * q if q >= reach else 0.0 for w, q in zip(plain, quality)]
    elif more_slots_follow:
        return admissible, plain
    else:
        weights = [w * q for w, q in zip(plain, quality)]
    return admissible, (weights if sum(weights) > 0 else plain)


def _choose_landing_candidate(candidates, remaining_seconds, lookup, more_slots_follow=False, rng=None):
    """Weighted choice per _landing_weights; ordered by track_id first, so
    pool/database order never changes a seeded result. None if no
    candidate is admissible."""
    rng = rng if rng is not None else random
    admissible, weights = _landing_weights(candidates, remaining_seconds, lookup, more_slots_follow)
    if not admissible:
        return None
    if sum(weights) <= 0:
        return rng.choice(admissible)
    return rng.choices(admissible, weights=weights, k=1)[0]


@dataclass
class SelectionDiagnostics:
    """Forward-compatible structured summary of how a build's category-
    random slots were filled (1.1 spec) -- NOT full advanced-rule
    support, just enough for an operator to see (via the SystemEvent
    _build_from_rotation emits) which selection mode ran where and how
    well landing pairs landed. Extend with more fields as future rule
    work needs them; this is deliberately a plain, mutable, JSON-
    serializable-via-as_detail() summary, not a persisted model."""
    normal_picks: int = 0
    landing_pairs: int = 0
    # Landing zone reached (EXACT_FIT_THRESHOLD_SECONDS < remaining <=
    # PAIR_LANDING_THRESHOLD_SECONDS) but no pair was actually used --
    # either structurally blocked (direct-track slot next, or no next
    # slot at all) or find_matched_pair found no valid pair. Each
    # fallback still produces exactly one exact_fit_picks entry.
    landing_pair_fallbacks: int = 0
    exact_fit_picks: int = 0
    direct_track_inserts: int = 0
    pool_exhausted_picks: int = 0  # pick_track returned None (slot skipped)
    # r0132: slots filled by the end-of-hour lookahead, and category slots
    # left unused because the walk had already landed within
    # DURATION_FIT_MARGIN (nothing fits; not a pool problem, never alarms).
    lookahead_picks: int = 0
    landed_unused_slots: int = 0
    landing_errors: list = field(default_factory=list)  # seconds, one per successful landing pair
    # r0198: slots that new music got by targeted exposure, those it won in a draw that preferred it, and those it got
    # without any preference (_count_new_music).
    promoted_picks: int = 0
    preferred_picks: int = 0
    ordinary_new_picks: int = 0
    holiday_fallbacks: int = 0  # r0198: slots that found no holiday Track, and were filled as ordinary ones
    unfilled: list = field(default_factory=list)  # the first slots left empty, and why (bounded)
    # r0199: what a Monitoring event needs to explain itself later, whatever is changed in the meantime. All bounded, and names
    # are copied. How each segment landed; slots that only separation relaxation could fill; fixed slots left out for a hold.
    landings: list = field(default_factory=list)
    relaxed: list = field(default_factory=list)
    relaxed_picks: int = 0
    held_slots: list = field(default_factory=list)

    MAX_UNFILLED = 12

    def note(self, which, entry):
        if len(which) < self.MAX_UNFILLED:
            which.append(entry)

    def note_unfilled(self, idx, category, reason, **facts):
        self.note(self.unfilled, {"slot": idx + 1, "category": category.name if category else None, "reason": reason,
                                  "category_id": category.pk if category else None, **facts})
    target_duration_seconds: float = NOMINAL_HOUR_SECONDS
    # How much shorter than a nominal hour this build's target was --
    # derived, not independently supplied; a genuine 0 and "no clock-
    # drift recovery attempted" are indistinguishable here by design,
    # since log_builder.py has no live-engine state of its own. The
    # engine emits its OWN separate diagnostic event for the clock-drift
    # PROJECTION itself (offset computation, MAX_CLOCK_RECOVERY_SECONDS
    # clamping) -- see engine.py.
    late_offset_seconds: float = 0.0

    def as_detail(self):
        return {
            "normal_picks": self.normal_picks,
            "landing_pairs": self.landing_pairs,
            "landing_pair_fallbacks": self.landing_pair_fallbacks,
            "exact_fit_picks": self.exact_fit_picks,
            "direct_track_inserts": self.direct_track_inserts,
            "pool_exhausted_picks": self.pool_exhausted_picks,
            "lookahead_picks": self.lookahead_picks,
            "landed_unused_slots": self.landed_unused_slots,
            "promoted_picks": self.promoted_picks,
            "preferred_picks": self.preferred_picks,
            "ordinary_new_picks": self.ordinary_new_picks,
            "holiday_fallbacks": self.holiday_fallbacks,
            "unfilled_slots": list(self.unfilled),
            "landings": list(self.landings),
            "relaxed_picks": self.relaxed_picks,
            "relaxed_slots": list(self.relaxed),
            "held_slots": list(self.held_slots),
            "landing_errors": [round(e, 1) for e in self.landing_errors],
            "target_duration_seconds": round(self.target_duration_seconds, 1),
            "late_offset_seconds": round(self.late_offset_seconds, 1),
        }

    def needs_operator_attention(self):
        """Monitoring philosophy (1.1 follow-up): Monitoring should tell
        the operator when the scheduler needs attention; ordinary logs
        explain what it did. A normal successful hour build -- one or
        more landing-pair fallbacks that resolved via exact-fit,
        clock-drift recovery shortening the target, a small/acceptable
        landing error, direct tracks inserted normally -- is NOT by
        itself abnormal and must not occupy the Monitoring Recent
        Events feed.

        Deliberately narrow, explicit predicate rather than "emit
        whenever any field is nonzero": a slot that came up completely
        empty (pool_exhausted_picks) or a landing pair that missed its
        target by more than the station's own configured fit tolerance
        (DURATION_FIT_MARGIN -- the same tolerance single-track exact-
        fit already uses, reused here rather than inventing a second,
        unrelated threshold) are the two conditions this module can
        currently detect that mean the intended hour plan genuinely
        could not be achieved.

        Two other conditions from the review are intentionally NOT
        checked here, because they already have their own, separate,
        pre-existing visibility and duplicating them here would need a
        backwards import from engine.py (a real circular-import risk --
        engine.py imports extensively FROM this module):
          - clock recovery hitting MAX_CLOCK_RECOVERY_SECONDS: already
            reported by engine.py's own "Clock-drift target clamped"
            event at the point the clamp is actually applied, before
            target_duration_seconds ever reaches this module.
          - build/persistence failure: already reported by engine.py's
            "Async hour-log build failed"/"...crashed" events, and a
            failure during selection itself never reaches this point at
            all (the exception propagates before this function's
            caller can call it).

        Pair-solver-budget exhaustion (find_matched_pair's
        PAIR_SOLVER_BUDGET_MS deadline) is NOT currently instrumented
        anywhere -- deliberately left uninstrumented in this pass
        rather than threading a new out-parameter through
        find_matched_pair's signature and every caller, which would be
        exactly the "large schema redesign" this pass is meant to
        avoid. A worthwhile small follow-up, not done here."""
        if self.pool_exhausted_picks > 0:
            return True
        if self.landing_errors and max(self.landing_errors) > DURATION_FIT_MARGIN:
            return True
        return False


def _resolve_slot_pool_context(category, target_datetime, recency_cfg, active_holiday_codes, daily_shares):
    """Per-slot setup shared by sequential single-track picking and
    landing-mode pair candidate extraction: effective recency
    separation, plus an INDEPENDENT per-slot holiday dice roll -- each
    slot's roll must never be merged with another slot's (1.1 spec's
    per-slot-independent-holiday-resolution invariant). Mirrors the
    holiday-injection logic _build_from_rotation has always used
    inline; factored out here so landing mode can resolve TWO slots'
    contexts independently without duplicating the dice-roll logic.

    Returns (artist_sep, title_sep, pool_override_qs, pool_key,
    exclude_holiday_codes) -- pool_key always resolves to a usable
    TrackIdentityCache key (holiday tuple, category id, or a fresh
    unique object as a last resort), matching pick_track's own
    effective_pool_key semantics exactly."""
    artist_sep, title_sep = get_separation(category, recency_cfg)

    is_music_slot = category is not None and category.kind.code == "music"
    chosen_holiday_codes = []
    if is_music_slot and active_holiday_codes:
        for code, share in daily_shares.items():
            if random.random() < share:
                chosen_holiday_codes.append(code)

    pool_override_qs = None
    pool_key = None
    exclude_holiday_codes = None
    if chosen_holiday_codes:
        pool_override_qs = _music_holiday_pool(chosen_holiday_codes, target_datetime)
        pool_key = ("holiday", tuple(sorted(chosen_holiday_codes)))
    elif is_music_slot and active_holiday_codes:
        exclude_holiday_codes = active_holiday_codes

    if pool_key is None:
        pool_key = ("category", category.id) if category is not None else object()

    return artist_sep, title_sep, pool_override_qs, pool_key, exclude_holiday_codes


def _landing_slot_candidates(category, target_datetime, pool_override_qs, exclude_holiday_codes,
                              exclude_track_ids, exclude_identity_keys,
                              hard_exclude_track_ids, hard_exclude_identity_keys,
                              identity_cache, pool_key, active_holiday_codes, policy=None, only_track_ids=None):
    """Builds the eligible-track pool for ONE slot's landing-mode
    candidate extraction and returns it as FitCandidates. Mirrors pick_
    track's own private pool-building (base pool -> exclude hard+
    history+identity-conflicting track ids -> exclude active-holiday-
    tagged tracks if requested) intentionally -- kept as a parallel,
    clearly-documented implementation rather than a shared refactor of
    pick_track's closures, since landing mode needs BOTH slots' full
    candidate pools up front (to hand to find_matched_pair) rather than
    picking one Track at a time the way pick_track's loosening loop
    does."""
    base_qs = pool_override_qs if pool_override_qs is not None else _tracks_for_category(category, target_datetime=target_datetime)
    combined_tracks = set(exclude_track_ids) | set(hard_exclude_track_ids)
    combined_identity_keys = set(exclude_identity_keys) | set(hard_exclude_identity_keys)
    identity_conflict_ids = identity_cache.conflicting_track_ids(pool_key, base_qs, combined_identity_keys)
    combined_tracks = combined_tracks | identity_conflict_ids

    qs = base_qs
    if only_track_ids is not None:
        qs = qs.filter(id__in=list(only_track_ids))
    if combined_tracks:
        qs = qs.exclude(id__in=combined_tracks)
    if exclude_holiday_codes:
        qs = qs.exclude(holidays__code__in=list(exclude_holiday_codes))

    return _extract_fit_candidates(qs, active_holiday_codes=active_holiday_codes, policy=policy)


def _targeted_pick(policy, category, target_datetime, remaining_seconds, artist_sep, title_sep, picked_tracks,
                   picked_identity_keys, exclude_holiday_codes, identity_cache, active_holiday_codes, airs_at):
    """Targeted exposure (roadmap 2.8-A): the new-music Track this slot should go to, or None for an ordinary pick. Only for a
    slot with plenty of the hour left, so that it never competes with the landing at a boundary. The Track must be eligible for
    this category's slot like any other, with FULL separation: nothing is loosened for it."""
    due = policy.due(category, airs_at)
    if not due:
        return None
    hard_ids, hard_keys = {t.id for t in picked_tracks}, set(picked_identity_keys)
    exclude_ids, exclude_keys = get_recent_exclusions(target_datetime, artist_sep, title_sep, picked_tracks, picked_identity_keys)
    candidates = [c for c in _landing_slot_candidates(
        category, target_datetime, None, exclude_holiday_codes, exclude_ids, exclude_keys, hard_ids, hard_keys, identity_cache,
        ("category", category.id), active_holiday_codes, policy, only_track_ids=due)
        if 0 < c.duration_seconds <= remaining_seconds + DURATION_FIT_MARGIN]
    if not candidates:
        return None
    chosen = _weighted_choice_by(candidates, lambda c: c.effective_weight * due[c.track_id])
    track = Track.objects.select_related("artist", "category").filter(pk=chosen.track_id).first()
    return _preferred(track, rotation_policy.TARGETED)


def _preferred(track, how):
    """The Track, marked with the new-music preference that it was drawn with; "" for none. Only for the diagnostics."""
    if track is not None:
        track.new_music_preference = how
    return track


def _relaxed(track, how):
    """The Track, marked with what it took to find it: "" full separation, "shorter" separation times, "none" but no repeat within
    the hour, or "repeat". Only for the diagnostics."""
    if track is not None:
        track.separation_relaxed = how
    return track


def _ordinary_ways(category, target_datetime, pool_override_qs, exclude_holiday_codes, active_holiday_codes):
    """After a music slot found nothing under the holiday rules: the ordinary pools it can still use, each given by the holiday
    codes to leave out. A holiday slot without a usable holiday Track becomes an ordinary one; and a category in which every
    Track is a holiday Track keeps them, rather than having none."""
    if pool_override_qs is not None:
        yield active_holiday_codes
    elif not exclude_holiday_codes:
        return
    pool = _tracks_for_category(category, target_datetime=target_datetime)
    if pool.exists() and not pool.exclude(holidays__code__in=list(active_holiday_codes)).exists():
        yield None


def pick_track(category, exclude_track_ids, exclude_identity_keys,
               artist_sep, title_sep, target_datetime,
               remaining_seconds=None, max_loosening=3,
               hard_exclude_track_ids=None, hard_exclude_identity_keys=None,
               active_holiday_codes=None,
               pool_override_qs=None, exclude_holiday_codes=None,
               identity_cache=None, pool_key=None, force_fit_mode=False,
               fit_max_overshoot_seconds=DURATION_FIT_MARGIN, relax_separation=True, policy=None, airs_at=None):
    """`exclude_*` are RECENCY-HISTORY exclusions -- they get progressively
    dropped by the loosening loop below if no candidate can be found.

    `force_fit_mode` (1.1 spec, second-pass correction): engages
    duration-aware exact-fit selection regardless of remaining_seconds'
    own relationship to EXACT_FIT_THRESHOLD_SECONDS. Used specifically
    by the landing-mode-pair-search-failed fallback in
    _build_from_rotation/fill_remaining_hour: once a build has already
    decided it's trying to land against a nearby wall-clock boundary
    (remaining_seconds is in the landing zone, well above
    EXACT_FIT_THRESHOLD_SECONDS) and a matched pair couldn't be found,
    the single-track fallback must STILL be duration-aware -- degrading
    to ordinary unconstrained weighted selection at that point would
    silently abandon the landing attempt entirely, picking essentially
    any track regardless of fit. Ordinary unconstrained selection
    remains correct and intentional everywhere remaining_seconds
    reflects genuine plentiful runway.

    `hard_exclude_*` are "already-picked in THIS build" exclusions -- they
    MUST hold through every loosening pass, otherwise a category with few
    eligible tracks (or a fresh build whose picks aren't yet persisted as
    LogItems) can pick the same track for multiple slots in the same
    hour.

    `exclude_identity_keys`/`hard_exclude_identity_keys` are sets of
    NORMALIZED IDENTITY KEYS (related_artists.track_identity_keys),
    not artist ids -- a candidate conflicts if its own identity set
    (primary artist + related artists) intersects the banned set. This
    is what makes related_artists actually participate in separation,
    fully mutually: if track B's primary artist appears in track A's
    related_artists, A's identity set contains B's key, so A is
    excluded once B has been picked/played recently -- and because set
    intersection is symmetric, the reverse (B excluded once A has been
    picked) also holds with no separate code path. Resolving "which
    pool track ids conflict with a banned key set" is delegated to
    `identity_cache` (a TrackIdentityCache) so the pool's identity data
    is loaded once per build, not once per pick_track call -- see that
    class's docstring. A caller that doesn't pass one gets a
    throwaway per-call cache (correct, just without the cross-call
    reuse benefit).

    `active_holiday_codes` drives the SQL boost inside _weighted_order:
    a track tagged with any currently-ramping Holiday sorts more likely
    within whichever pool it competes in. Used for BOTH pool modes
    below.

    `pool_override_qs` overrides the default `_tracks_for_category`
    pool. Used by _build_from_rotation when a music-kind slot's
    per-holiday dice roll came up "yes" -- the pool becomes a
    station-wide music-kind holiday queryset instead of THIS slot's
    normal category. See _music_holiday_pool. `pool_key` should be
    passed alongside it (see TrackIdentityCache) so the holiday pool's
    identity data is cached correctly.

    `exclude_holiday_codes` excludes tracks tagged with any of those
    codes from whichever pool is in play. Used when the dice roll came
    up "no" for a music-kind slot on a holiday day -- prevents holiday-
    tagged tracks from leaking through the SLOT'S normal category
    filing and inflating the effective share beyond the target.

    `fit_max_overshoot_seconds` / `relax_separation` exist only for the
    engine's end-of-hour closing fill (fill_remaining_hour's
    `closing_fill`): an exact-fit pick that may not end after the
    remaining time at all, and that is skipped rather than chosen by
    loosening separation or repeating a track. Every other caller keeps
    the defaults, which are the historical behaviour.

    `airs_at` (default: target_datetime) is when this slot airs, which
    decides whether a Track is new music then. New music is preferred only
    in the first, unloosened draw of a slot with plenty of the hour left:
    whatever became eligible because separation was loosened, or a repeat,
    is drawn by weight and rest alone.
    """
    # EXACT_FIT_THRESHOLD_SECONDS (1.1 spec) supersedes the historical
    # single-tier DURATION_FIT_THRESHOLD as the exact-fit engagement
    # point -- DURATION_FIT_THRESHOLD is kept defined (DURATION_FIT_
    # MARGIN, its sibling, is still used by _pick_best_fit's overshoot
    # tolerance) but no longer drives this decision. force_fit_mode
    # (see docstring above) engages it unconditionally.
    fit_mode = force_fit_mode or (remaining_seconds is not None and remaining_seconds < EXACT_FIT_THRESHOLD_SECONDS)
    hard_exclude_track_ids = set(hard_exclude_track_ids or ())
    hard_exclude_identity_keys = set(hard_exclude_identity_keys or ())
    identity_cache = identity_cache if identity_cache is not None else TrackIdentityCache()
    policy = policy or rotation_policy.load(at=airs_at or target_datetime)
    chances = {"active_holiday_codes": active_holiday_codes, "policy": policy}
    near_the_end = fit_mode or (remaining_seconds is not None and remaining_seconds <= PAIR_LANDING_THRESHOLD_SECONDS)
    promoted = frozenset() if near_the_end else policy.boosted(category, airs_at or target_datetime)

    # Effective cache key for THIS pool -- stable across every
    # _build_qs() call within this one pick_track invocation (the
    # loosening loop never changes category/pool_override_qs), so
    # computed once here rather than inside _build_qs(). Falls back to
    # a guaranteed-unique key (no cross-call cache reuse, but still
    # correct) when the caller didn't pass one for a holiday pool --
    # every real call site in this module does pass one.
    if pool_key is not None:
        effective_pool_key = pool_key
    elif pool_override_qs is None and category is not None:
        effective_pool_key = ("category", category.id)
    else:
        effective_pool_key = object()

    # Note: sep=0 opts a category out of the RECENCY-window exclusion
    # (via get_separation returning 0 and the loosening loop treating
    # the window as empty), but NOT out of within-build hard exclusion.
    # Hard exclusion is orthogonal to recency -- it's "did I already
    # pick this track/artist in THIS hour's build" -- and it still
    # applies here so that a category with a pool of N > 1 (e.g. Local
    # Legends Tag with 9 tracks, sep=0) cycles through its pool within
    # the hour instead of picking the same track repeatedly. Pool-of-1
    # categories like WxTemp still work: their single track survives
    # via the pool-exhaustion fallback at the bottom of this function,
    # which drops hard_exclude_track_ids as a last resort.

    def _base_pool_qs():
        # Base pool: either the caller's override (holiday-slot
        # injection) or the slot's normal category pool. Kept
        # UNNARROWED (no excludes applied) -- this is exactly what
        # TrackIdentityCache should load/cache for `effective_pool_key`.
        if pool_override_qs is not None:
            return pool_override_qs
        return _tracks_for_category(category, target_datetime=target_datetime)

    def _build_qs():
        base_qs = _base_pool_qs()
        qs = base_qs
        combined_tracks = set(exclude_track_ids) | hard_exclude_track_ids
        combined_identity_keys = set(exclude_identity_keys) | hard_exclude_identity_keys
        identity_conflict_ids = identity_cache.conflicting_track_ids(
            effective_pool_key, base_qs, combined_identity_keys,
        )
        combined_tracks = combined_tracks | identity_conflict_ids
        if combined_tracks:
            qs = qs.exclude(id__in=combined_tracks)
        if exclude_holiday_codes:
            # Non-holiday-slot mode: pull holiday-tagged tracks OUT so
            # they can't leak into an ordinary music slot through their
            # normal category filing. Excluded via M2M through-join;
            # .distinct() from _tracks_for_category handles the
            # multi-tag edge case.
            qs = qs.exclude(holidays__code__in=list(exclude_holiday_codes))
        return qs

    for attempt in range(max_loosening + 1):
        qs = _build_qs()
        if fit_mode:
            track = _pick_best_fit(qs, remaining_seconds, max_overshoot_seconds=fit_max_overshoot_seconds, **chances)
        else:
            track = _weighted_order(qs, promoted=promoted, **chances).first()

        if track:
            return _preferred(_relaxed(track, "shorter" if attempt else ""), rotation_policy.WEIGHTED if track.pk in promoted else "")
        promoted = frozenset()
        if not relax_separation:
            return None

        artist_sep = artist_sep / 2.0
        title_sep = title_sep / 2.0

        loosened_exclude_tracks = set()
        loosened_exclude_identity_keys = set()

        if artist_sep > 0 or title_sep > 0:
            cutoff = target_datetime - timedelta(hours=max(artist_sep, title_sep))
            # See get_recent_exclusions for why played_at__isnull=False
            # is on this query too -- symmetry.
            recent = (
                LogItem.objects
                .filter(
                    scheduled_time__gte=cutoff, scheduled_time__lt=target_datetime,
                    played_at__isnull=False,
                )
                .select_related("track", "track__artist")
            )
            artist_cutoff = target_datetime - timedelta(hours=artist_sep)
            title_cutoff = target_datetime - timedelta(hours=title_sep)
            for item in recent:
                if not item.track_id:
                    continue
                if item.scheduled_time >= title_cutoff:
                    loosened_exclude_tracks.add(item.track_id)
                if item.scheduled_time >= artist_cutoff:
                    # Related-artist history loosens at the same point
                    # and by the same amount as ordinary artist
                    # history -- it's folded into the same
                    # artist_sep-gated branch, not a separate schedule.
                    loosened_exclude_identity_keys |= track_identity_keys(
                        item.track.artist.name if item.track.artist_id else None,
                        item.track.related_artists,
                    )

        # Only the recency-history part gets rebuilt; hard exclusions
        # (caller's accumulator of already-picked-in-this-build tracks)
        # are preserved via _build_qs() unioning them back in.
        exclude_track_ids = loosened_exclude_tracks
        exclude_identity_keys = loosened_exclude_identity_keys

    # Final pass: drop history exclusions AND hard artist separation,
    # keep only hard TRACK exclusion. Rationale: "don't play the same
    # track twice in one hour" is a stronger invariant than "don't play
    # the same artist too close together" -- yield the soft one first.
    exclude_track_ids = set()
    exclude_identity_keys = set()
    hard_exclude_identity_keys = set()
    qs = _build_qs()
    if fit_mode:
        track = _pick_best_fit(qs, remaining_seconds, max_overshoot_seconds=fit_max_overshoot_seconds, **chances)
    else:
        track = _weighted_order(qs, **chances).first()
    if track is not None:
        return _relaxed(track, "none")

    # Pool-exhaustion fallback: drop the hard TRACK exclusion too. This
    # is what lets a pool-of-1 category (e.g. WxTemp, Legal ID, all the
    # imaging tag categories) still pick its single track on a second
    # slot in the same hour -- the hard-exclude accumulator holds it
    # otherwise. Also what lets a small-pool category (e.g. Local
    # Legends Tag with 9 tracks) re-cycle once every track has been
    # picked in the current build. Reaching this fallback for a
    # well-populated music category would mean the entire category is
    # empty or otherwise unpickable -- returning None below is then the
    # right answer and the caller emits a "no track survived" warning.
    hard_exclude_track_ids = set()
    qs = _build_qs()
    if fit_mode:
        return _relaxed(_pick_best_fit(qs, remaining_seconds, max_overshoot_seconds=fit_max_overshoot_seconds, **chances), "repeat")
    return _relaxed(_weighted_order(qs, **chances).first(), "repeat")


MAX_FILL_TRACKS = 200  # safety cap against a runaway loop on bad data


def _identity_keys_for_picks(picks):
    """Bulk-loaded (single query, regardless of how many picks) union
    of identity keys for every track already in `picks` -- avoids
    relying on `track.artist` being preloaded on whatever produced
    these Track objects (pick_track's own Track.objects.get(), a
    playlist item, or a rotation slot's direct-track insert may not
    have select_related('artist')), which would otherwise be one lazy
    query per pick for a fully-populated hour (~15-20 items).

    r0135: a pick whose Track was deleted (an approved LogItem kept with
    track=None by on_delete=SET_NULL) has no identity to contribute."""
    track_ids = [p["track"].id for p in picks if p.get("track") is not None]
    if not track_ids:
        return set()
    rows = Track.objects.filter(id__in=track_ids).values_list("id", "artist__name", "related_artists")
    by_id = {tid: track_identity_keys(name, related) for tid, name, related in rows}
    keys = set()
    for tid in track_ids:
        keys |= by_id.get(tid, frozenset())
    return keys


def fill_remaining_hour(picks, accumulated_seconds, target_datetime,
                        active_holiday_codes=None, daily_shares=None,
                        identity_cache=None, target_duration_seconds=NOMINAL_HOUR_SECONDS,
                        scheduled_time_offset_seconds=0.0, closing_fill=False, policy=None):
    """Top up `picks` with fallback-category tracks (admin-configured via
    LogFillConfig) until `target_duration_seconds` is filled, or as
    tightly as duration-fit allows. Called after any build path in case
    it comes up short (e.g. a playlist/rotation that doesn't sum to the
    target on its own). `target_duration_seconds` defaults to a full
    nominal hour (3600s); the engine's own auto-build passes a shorter
    computed target when clock-drift recovery says the upcoming hour will
    start late -- see engine.py.

    `picks` may already contain explicit playlist items or rotation
    picks -- their identity sets (primary + related artists) are
    seeded into this function's own hard-exclusion accumulator below,
    so an explicit playlist/rotation item still blocks a same-identity
    fill pick even though it was never itself chosen via pick_track().

    Holiday injection: caller passes `active_holiday_codes` (list of
    codes currently in ramp) and `daily_shares` (dict of code -> [0..1]
    linear-tent share for today). Each fill pick rolls per-holiday dice
    the same way _build_from_rotation does. Callers that don't want
    holiday behavior pass both as None.

    `identity_cache`: pass the same TrackIdentityCache the caller's
    other pick_track() calls in this build are using, so the fallback
    category's pool data is reused rather than reloaded. Defaults to a
    fresh one if not given.

    `closing_fill` (engine live fill only; every build path leaves it
    False): fill a remainder at or below DURATION_FIT_MARGIN, which this
    function otherwise leaves alone. Each pick must END within the
    remaining time (zero overshoot) and keeps full separation -- no
    loosening, no repeated track; when nothing fits, nothing is added."""
    remaining = target_duration_seconds - accumulated_seconds
    stop_at = 0.0 if closing_fill else DURATION_FIT_MARGIN
    if remaining <= stop_at:
        return picks, accumulated_seconds

    cfg = LogFillConfig.load()
    if cfg.strategy == "fixed_category":
        category = cfg.fallback_category
    else:
        category = picks[-1]["category"] if picks else None
    if category is None:
        return picks, accumulated_seconds

    identity_cache = identity_cache if identity_cache is not None else TrackIdentityCache()
    policy = policy or rotation_policy.load(
        at=target_datetime + timedelta(seconds=scheduled_time_offset_seconds + accumulated_seconds))
    recency_cfg = RecencyConfig.load()
    # r0135: the engine's live fill passes its whole in-memory queue, which can
    # hold approved rows whose Track was later deleted (track=None). They stay
    # in `picks` -- the caller slices new picks off by the original length --
    # but exclude nothing; every remaining Track keeps its separation weight.
    picked_tracks = [p["track"] for p in picks if p.get("track") is not None]
    picked_identity_keys = _identity_keys_for_picks(picks)

    # Playlist branch and other callers may not thread state through --
    # compute a best-effort default here.
    if active_holiday_codes is None:
        active_holidays = _active_holidays_at(target_datetime)
        active_holiday_codes = [h.code for h in active_holidays]
        daily_shares = {
            h.code: _holiday_daily_share(h, target_datetime.date())
            for h in active_holidays
        }
    if daily_shares is None:
        daily_shares = {}

    is_music_fill = category is not None and category.kind.code == "music"

    def _append_fill_pick(track):
        nonlocal accumulated_seconds, remaining
        track_duration = effective_airtime_seconds(track)
        scheduled_time = target_datetime + timedelta(
            seconds=scheduled_time_offset_seconds + accumulated_seconds
        )
        picks.append({
            "position": len(picks),
            "scheduled_time": scheduled_time,
            "track": track,
            "category": category,
            # Roadmap 2.27 provenance; append_fill_items records live fill
            # as live_fill regardless.
            "origin": LogItem.ORIGIN_GENERATED_FILL,
            "preference": getattr(track, "new_music_preference", ""),
            "relaxed": getattr(track, "separation_relaxed", ""),
        })
        # Always accumulate for within-build hard exclusion; see the
        # parallel comment in _build_from_rotation and pick_track's
        # pool-exhaustion fallback.
        picked_tracks.append(track)
        picked_identity_keys.update(track_identity_keys(
            track.artist.name if track.artist_id else None, track.related_artists,
        ))
        policy.picked(track, category, scheduled_time)
        accumulated_seconds += track_duration
        remaining = target_duration_seconds - accumulated_seconds
        return track_duration

    for _ in range(MAX_FILL_TRACKS):
        if remaining <= stop_at:
            break
        airs_at = target_datetime + timedelta(seconds=scheduled_time_offset_seconds + accumulated_seconds)
        artist_sep, title_sep = get_separation(category, recency_cfg)
        exclude_track_ids, exclude_identity_keys = get_recent_exclusions(
            target_datetime, artist_sep, title_sep, picked_tracks, picked_identity_keys,
        )

        # Same per-holiday dice roll as the main rotation loop -- only
        # ONE roll per iteration here (not two independent ones like
        # _build_from_rotation's landing-mode pairing), since a fill
        # pair always draws both tracks from this same repeating
        # category, unlike two distinct rotation slots that could
        # differ in category.
        chosen_holiday_codes = []
        if is_music_fill and active_holiday_codes:
            for code, share in daily_shares.items():
                if random.random() < share:
                    chosen_holiday_codes.append(code)
        pool_override_qs = None
        pool_key = None
        exclude_holiday_codes = None
        if chosen_holiday_codes:
            pool_override_qs = _music_holiday_pool(chosen_holiday_codes, target_datetime)
            pool_key = ("holiday", tuple(sorted(chosen_holiday_codes)))
        elif is_music_fill and active_holiday_codes:
            exclude_holiday_codes = active_holiday_codes

        # Landing zone (1.1 spec problem #3/#5: fill_remaining_hour
        # didn't jointly optimize fill pairs) -- try pairing two tracks
        # from this SAME category pool before falling back to a single
        # exact-fit pick. Mirrors _build_from_rotation's landing-mode
        # branch, adapted for one repeating pool instead of two
        # independently-resolved rotation slots.
        if not closing_fill and EXACT_FIT_THRESHOLD_SECONDS < remaining <= PAIR_LANDING_THRESHOLD_SECONDS:
            hard_exclude_track_ids = {t.id for t in picked_tracks}
            hard_exclude_identity_keys = set(picked_identity_keys)
            candidates = _landing_slot_candidates(
                category, target_datetime, pool_override_qs, exclude_holiday_codes,
                exclude_track_ids, exclude_identity_keys,
                hard_exclude_track_ids, hard_exclude_identity_keys,
                identity_cache, pool_key, active_holiday_codes, policy,
            )
            pair_result = find_matched_pair(candidates, candidates, remaining_seconds=remaining)
            if pair_result is not None:
                resolved = {
                    t.id: t for t in Track.objects.select_related("artist", "category").filter(
                        id__in=[pair_result.candidate_a.track_id, pair_result.candidate_b.track_id],
                    )
                }
                track_a = resolved.get(pair_result.candidate_a.track_id)
                track_b = resolved.get(pair_result.candidate_b.track_id)
                if track_a is not None and track_b is not None:
                    _append_fill_pick(track_a)
                    _append_fill_pick(track_b)
                    continue
                # Resolved ids vanished between selection and lookup --
                # fall through to the single-track fallback below.

        # force_fit_mode whenever remaining is at or below the landing
        # threshold -- covers both the direct exact-fit case (remaining
        # <= EXACT_FIT_THRESHOLD_SECONDS, where pick_track's own
        # internal check would already trigger fit_mode; forcing it
        # here too is redundant but harmless) AND, critically, the
        # landing-zone-pair-search-just-failed fallback reached from
        # above: `remaining` there is still > EXACT_FIT_THRESHOLD_
        # SECONDS, so without forcing, this call would silently use
        # ordinary unconstrained weighted selection instead of staying
        # duration-aware (second-pass correction).
        def _pick(pool_override_qs, pool_key, exclude_holiday_codes):
            return pick_track(
                category, exclude_track_ids, exclude_identity_keys,
                artist_sep, title_sep, target_datetime,
                remaining_seconds=remaining,
                hard_exclude_track_ids={t.id for t in picked_tracks},
                hard_exclude_identity_keys=set(picked_identity_keys),
                active_holiday_codes=active_holiday_codes,
                pool_override_qs=pool_override_qs,
                exclude_holiday_codes=exclude_holiday_codes,
                identity_cache=identity_cache,
                pool_key=pool_key,
                force_fit_mode=closing_fill or remaining <= PAIR_LANDING_THRESHOLD_SECONDS,
                fit_max_overshoot_seconds=0.0 if closing_fill else DURATION_FIT_MARGIN,
                relax_separation=not closing_fill,
                policy=policy, airs_at=airs_at,
            )

        track = None
        if remaining > PAIR_LANDING_THRESHOLD_SECONDS and pool_override_qs is None:
            track = _targeted_pick(policy, category, target_datetime, remaining, artist_sep, title_sep, picked_tracks,
                                   picked_identity_keys, exclude_holiday_codes, identity_cache, active_holiday_codes, airs_at)
        if track is None:
            track = _pick(pool_override_qs, pool_key, exclude_holiday_codes)
        if track is None and is_music_fill:
            for without in _ordinary_ways(category, target_datetime, pool_override_qs, exclude_holiday_codes, active_holiday_codes):
                if (track := _pick(None, None, without)) is not None:
                    break
        if track is None:
            break  # nothing eligible even after loosening — stop gracefully

        track_duration = _append_fill_pick(track)
        if track_duration <= 0:
            break  # avoid infinite loop on zero-duration data

    return picks, accumulated_seconds


@dataclass
class SegmentPlan:
    """One programming source to walk inside a combined hour build."""
    kind: str                      # "rotation" | "playlist"
    source: object                 # Rotation | Playlist
    start_minute: int = 0
    origin: str | None = None      # "weekly" | "date_override" | None (direct build)
    block_id: int | None = None
    slots: list | None = None
    items: list | None = None
    empty: bool = False
    held_track_ids: set = field(default_factory=set)     # of its fixed slots or items
    elapsed: bool = False          # window ended before a late start; never built or validated

    @property
    def name(self):
        return self.source.name


def _plan_for_rotation(rotation):
    return SegmentPlan(kind="rotation", source=rotation)


def _plan_for_playlist(playlist):
    return SegmentPlan(kind="playlist", source=playlist)


def _plan_for_segment(segment):
    block = segment.block
    plan = SegmentPlan(
        kind="playlist" if block.playlist_id else "rotation",
        source=block.playlist if block.playlist_id else block.rotation,
        start_minute=segment.start_minute, origin=segment.origin, block_id=block.pk,
    )
    return plan


@dataclass
class HourBuildContext:
    """Selection state for ONE combined hour build.

    Every segment of the hour shares this object, so tracks and artist
    identities picked by an earlier segment (including explicit Playlist
    items) keep excluding later Rotation picks, timing is one continuous
    clock, and the hour is persisted exactly once.
    """
    target_date: object
    hour: int
    target_datetime: object
    target_duration_seconds: float
    recency_cfg: object
    active_holiday_codes: list
    daily_shares: dict
    identity_cache: object
    diagnostics: object
    picks: list = field(default_factory=list)
    picked_tracks: list = field(default_factory=list)
    picked_identity_keys: set = field(default_factory=set)
    accumulated_seconds: float = 0.0
    scheduled_time_offset_seconds: float = 0.0
    rotation_walked: bool = False
    held_track_ids: set = field(default_factory=set)     # of the segment being walked
    policy: object = rotation_policy.DEFAULT             # as it was when this build began
    segment: dict = field(default_factory=dict)          # names and times of the segment being walked, for the diagnostics
    segment_began: float = 0.0

    def record_pick(self, track, category):
        self.picks.append({
            "position": len(self.picks),
            "scheduled_time": self.target_datetime + timedelta(
                seconds=self.scheduled_time_offset_seconds + self.accumulated_seconds
            ),
            "track": track,
            "category": category,
        })
        self.picked_tracks.append(track)
        self.picked_identity_keys.update(track_identity_keys(
            track.artist.name if track.artist_id else None, track.related_artists,
        ))
        self.policy.picked(track, category, self.picks[-1]["scheduled_time"])
        self.accumulated_seconds += effective_airtime_seconds(track)

    def resync_from_picks(self):
        """Re-derive the exclusion state after fill_remaining_hour appended
        picks to the shared list (in place, so existing references stay valid)."""
        self.picked_tracks[:] = [pick["track"] for pick in self.picks]
        self.picked_identity_keys.clear()
        self.picked_identity_keys.update(_identity_keys_for_picks(self.picks))


def _new_hour_context(target_date, hour, target_duration_seconds):
    recency_cfg = RecencyConfig.load()
    target_datetime = timezone.make_aware(datetime.combine(target_date, time(hour, 0)))
    # Station-wide holiday injection state, computed once per hour build
    # (see the long comment history in _walk_rotation_segment's callers).
    active_holidays = _active_holidays_at(target_datetime)
    return HourBuildContext(
        target_date=target_date, hour=hour, target_datetime=target_datetime,
        target_duration_seconds=target_duration_seconds, recency_cfg=recency_cfg,
        active_holiday_codes=[h.code for h in active_holidays],
        daily_shares={h.code: _holiday_daily_share(h, target_datetime.date()) for h in active_holidays},
        identity_cache=TrackIdentityCache(),
        diagnostics=SelectionDiagnostics(
            target_duration_seconds=target_duration_seconds,
            late_offset_seconds=max(0.0, NOMINAL_HOUR_SECONDS - target_duration_seconds),
        ),
        policy=rotation_policy.load(building=(target_date, hour), at=target_datetime),
    )


def _slot_label(idx, category):
    return f"Slot {idx + 1} ({category.name if category else '?'})"


def _lookahead_pick(ctx, slots, idx, window, category, remaining, artist_sep, title_sep,
                    pool_override_qs, pool_key, exclude_holiday_codes):
    """r0132: one lookahead pick for slots[idx] (see _landing_lookahead_table).
    The current slot uses its own resolved pool and exclusions; the later
    window slots use their ordinary category pools under the same exclusions
    (their holiday dice are rolled only at their own turn). Returns a Track,
    or None so the caller falls back to the ordinary duration-aware pick."""
    hard_ids = {t.id for t in ctx.picked_tracks}
    hard_keys = set(ctx.picked_identity_keys)
    exclude_ids, exclude_keys = get_recent_exclusions(
        ctx.target_datetime, artist_sep, title_sep, ctx.picked_tracks, ctx.picked_identity_keys,
    )
    candidates = _landing_slot_candidates(
        category, ctx.target_datetime, pool_override_qs, exclude_holiday_codes, exclude_ids, exclude_keys,
        hard_ids, hard_keys, ctx.identity_cache, pool_key, ctx.active_holiday_codes, ctx.policy,
    )
    pools = {} if pool_override_qs is not None else {category.id: candidates}
    later_pools = []
    for later in slots[idx + 1:idx + window]:
        if later.category_id not in pools:
            later_artist_sep, later_title_sep = get_separation(later.category, ctx.recency_cfg)
            later_ids, later_keys = get_recent_exclusions(
                ctx.target_datetime, later_artist_sep, later_title_sep, ctx.picked_tracks, ctx.picked_identity_keys,
            )
            no_holiday = ctx.active_holiday_codes if later.category.kind.code == "music" else None
            pools[later.category_id] = _landing_slot_candidates(
                later.category, ctx.target_datetime, None, no_holiday or None, later_ids, later_keys,
                hard_ids, hard_keys, ctx.identity_cache, ("category", later.category_id), ctx.active_holiday_codes,
                ctx.policy,
            )
        later_pools.append(pools[later.category_id])
    more_slots_follow = idx + window < len(slots) and not slots[idx + window].track_id
    lookup = _landing_lookahead_table(
        later_pools, remaining, deadline=monotonic() + PAIR_SOLVER_BUDGET_MS / 1000.0,
    )
    chosen = _choose_landing_candidate(candidates, remaining, lookup, more_slots_follow) if lookup is not None else None
    if chosen is None:
        return None
    return Track.objects.select_related("artist", "category").filter(id=chosen.track_id).first()


def _is_music_slot(slot):
    """r0132: the lookahead plans only consecutive music-category slots."""
    return not slot.track_id and slot.category is not None and slot.category.kind.code == "music"


def _why_unfilled(category, target_datetime, remaining_seconds):
    """``(reason, counts)``: why a slot of this category stayed empty, for the operator. Separation is never the reason: pick_track
    loosens it, and at last even repeats a Track, before it gives up. ``counts``: how many Tracks each rule left."""
    if category is None:
        return "the slot has no category", {}
    filed = Track.objects.filter(
        Q(category=category)
        | Q(pk__in=Track.additional_categories.through.objects.filter(category=category).values("track_id")))
    counts = {"tracks": (total := filed.count())}
    if not total:
        return "the category has no Tracks", counts
    approved = filed.filter(ready2air=True)
    counts["ready_to_air"] = ready = approved.count()
    if not ready:
        return f"none of the category's {total} Track(s) is Ready to Air", counts
    counts["not_on_hold"] = media_holds.without_held(approved).count()
    if not counts["not_on_hold"]:
        return f"all {ready} Ready to Air Track(s) of the category are on hold in Media Review", counts
    counts["usable_at_this_hour"] = usable = _tracks_for_category(category, target_datetime=target_datetime).count()
    if not usable:
        return f"all {ready} Ready to Air Track(s) of the category are blocked at this hour", counts
    return f"none of the category's {usable} usable Track(s) fits the {int(remaining_seconds)} seconds that are left", counts


def _airs(ctx, seconds):
    """A point of the build clock as the log's own time, for a diagnostic entry."""
    at = ctx.target_datetime + timedelta(seconds=ctx.scheduled_time_offset_seconds + seconds)
    return timezone.localtime(at).strftime("%H:%M:%S")


def _note_landing(ctx, kind, target, reached, slot):
    """``target`` and ``reached`` are on the build clock; what filler adds afterwards is noted by _plan_hour."""
    segment = ctx.segment
    ctx.diagnostics.note(ctx.diagnostics.landings, {
        **segment, "kind": kind, "slot": slot, "target_seconds": round(target - ctx.segment_began, 1),
        "selected_seconds": round(reached - ctx.segment_began, 1), "error_seconds": round(reached - target, 1),
        "tolerance_seconds": DURATION_FIT_MARGIN})


def _walk_rotation_segment(ctx, slots, segment_end_seconds, observer=None):
    """Walk one rotation's slots into the shared context until the segment's
    budget is reached. `segment_end_seconds` plays the role the hour's
    target_duration_seconds always had, so the end-of-hour lookahead /
    exact-fit engage as the SEGMENT boundary approaches (boundary landing,
    never a hard cut). Every pick is an ordinary, independent LogItem: the
    lookahead is a build-time planning aid only and persists nothing."""
    ctx.rotation_walked = True
    recency_cfg = ctx.recency_cfg
    target_datetime = ctx.target_datetime
    active_holiday_codes = ctx.active_holiday_codes
    daily_shares = ctx.daily_shares
    identity_cache = ctx.identity_cache
    picks = ctx.picks
    picked_tracks = ctx.picked_tracks
    picked_identity_keys = ctx.picked_identity_keys
    accumulated_seconds = ctx.accumulated_seconds
    diagnostics = ctx.diagnostics
    target_duration_seconds = segment_end_seconds

    def _append_pick(track, category, label=None, slot=None):
        nonlocal accumulated_seconds
        if observer is not None and label is not None:
            observer.on_pick(track, label)
        track_duration = effective_airtime_seconds(track)
        scheduled_time = target_datetime + timedelta(
            seconds=ctx.scheduled_time_offset_seconds + accumulated_seconds
        )
        picks.append({
            "position": len(picks),
            "scheduled_time": scheduled_time,
            "track": track,
            "category": category,
            "preference": getattr(track, "new_music_preference", ""),
            "relaxed": getattr(track, "separation_relaxed", ""),
            "slot": slot,
        })
        # Always accumulate for within-build hard exclusion, regardless
        # of sep values. sep=0 opts out of the recency-window exclusion
        # (get_separation returns 0 -> no cross-hour recency block) but
        # NOT out of "did I already pick this in THIS build" cycling.
        # See pick_track's header + pool-exhaustion fallback.
        picked_tracks.append(track)
        picked_identity_keys.update(track_identity_keys(
            track.artist.name if track.artist_id else None, track.related_artists,
        ))
        ctx.policy.picked(track, category, scheduled_time)
        accumulated_seconds += track_duration

    def _sequential_pick(category, artist_sep, title_sep, pool_override_qs, pool_key,
                          exclude_holiday_codes, remaining, airs_at, force_fit_mode=False):
        """Single-track pick via pick_track -- used for NORMAL mode
        (remaining_seconds simply reported for logging; pick_track's own
        fit_mode only engages below EXACT_FIT_THRESHOLD_SECONDS) and for
        EXACT-FIT mode (direct, or as landing mode's fallback when a
        pair can't be formed -- that call site passes force_fit_mode=
        True, since remaining is still in the landing zone, well above
        EXACT_FIT_THRESHOLD_SECONDS, and must stay duration-aware rather
        than falling through to pick_track's own ordinary unconstrained
        dispatch for that range)."""
        exclude_track_ids, exclude_identity_keys = get_recent_exclusions(
            target_datetime, artist_sep, title_sep, picked_tracks, picked_identity_keys,
        )
        return pick_track(
            category, exclude_track_ids, exclude_identity_keys,
            artist_sep, title_sep, target_datetime,
            remaining_seconds=remaining,
            hard_exclude_track_ids={t.id for t in picked_tracks},
            hard_exclude_identity_keys=set(picked_identity_keys),
            active_holiday_codes=active_holiday_codes,
            pool_override_qs=pool_override_qs,
            exclude_holiday_codes=exclude_holiday_codes,
            identity_cache=identity_cache,
            pool_key=pool_key,
            force_fit_mode=force_fit_mode,
            policy=ctx.policy, airs_at=airs_at,
        )

    lookahead_engaged = False
    landing_open = False  # a lookahead-planned music run is in progress
    landing_error = None
    landed_at = None      # (slots walked, build clock) where the planned music run ended
    idx = 0
    while idx < len(slots):
        slot = slots[idx]
        if landing_open and not _is_music_slot(slot):
            # The planned music run ends here. Later direct/non-music airtime
            # can only improve its landing error, never inflate it.
            landing_error = abs(target_duration_seconds - accumulated_seconds)
            landed_at = idx, accumulated_seconds
            lookahead_engaged = landing_open = False

        if slot.track_id in ctx.held_track_ids:
            # An operator's hold: the slot is left out, nothing takes its place.
            diagnostics.note(diagnostics.held_slots, {**ctx.segment, "slot": idx + 1, "track_id": slot.track_id, "title": slot.track.title,
                                                      "at": _airs(ctx, accumulated_seconds)})
            if observer is not None:
                observer.on_held(slot.track, _slot_label(idx, slot.track.category))
            idx += 1
            continue

        if slot.track_id:
            # Direct track insert — the hybrid rotation/playlist ask.
            # Skips recency separation entirely on the way in, even for a
            # music track that would otherwise violate it; the LogItem it
            # still produces below (with a real scheduled_time) is what
            # makes it count as "recently played" for any category slots
            # that come after it, in this build or future ones. NEVER
            # replaced/reordered/skipped/treated-as-a-candidate-pool by
            # landing planning -- the lookahead window below always stops
            # before a direct-track or non-music slot.
            _append_pick(slot.track, slot.track.category, _slot_label(idx, slot.track.category), idx + 1)
            diagnostics.direct_track_inserts += 1
            idx += 1
            if accumulated_seconds >= target_duration_seconds:
                break
            continue

        category = slot.category
        remaining = target_duration_seconds - accumulated_seconds
        airs_at = target_datetime + timedelta(seconds=ctx.scheduled_time_offset_seconds + accumulated_seconds)
        # Consecutive MUSIC slots from here (0 for a non-music slot), stopping
        # before any direct-track or non-music slot: those are never planned
        # through, replaced, reordered or reserved around.
        window = 0
        while (window < LANDING_LOOKAHEAD_MAX_SLOTS and idx + window < len(slots)
               and _is_music_slot(slots[idx + window])):
            window += 1

        if remaining > PAIR_LANDING_THRESHOLD_SECONDS:
            # Normal mode: unchanged sequential weighted-random picking.
            mode = "normal"
        elif remaining > DURATION_FIT_MARGIN and window and (window >= 2 or lookahead_engaged):
            # A landing sequence, once started, is finished by the same
            # planner, so its last slot takes the landing it planned for.
            mode = "lookahead"
        elif remaining <= EXACT_FIT_THRESHOLD_SECONDS:
            mode = "exact_fit"
        else:
            # Landing zone, not lookahead: a non-music slot attempts r0131's
            # two-slot matched pair below; otherwise (or if no pair forms)
            # one duration-aware (force_fit_mode) pick, r0131's fallback.
            mode = "landing"

        # Each slot resolves its own context (and holiday dice) exactly
        # once, at its own turn -- the lookahead never rolls for later slots.
        artist_sep, title_sep, pool_override_qs, pool_key, exclude_holiday_codes = (
            _resolve_slot_pool_context(category, target_datetime, recency_cfg, active_holiday_codes, daily_shares)
        )
        if mode == "landing":
            next_slot = slots[idx + 1] if idx + 1 < len(slots) else None
            if window == 0 and next_slot is not None and not next_slot.track_id:
                # r0131 matched pair, unchanged, for a NON-MUSIC slot A and
                # the immediately following category slot B (never a direct).
                category_b = next_slot.category
                ctx_b = _resolve_slot_pool_context(category_b, target_datetime, recency_cfg, active_holiday_codes, daily_shares)
                artist_sep_b, title_sep_b, pool_override_qs_b, pool_key_b, exclude_holiday_codes_b = ctx_b

                hard_exclude_track_ids = {t.id for t in picked_tracks}
                hard_exclude_identity_keys = set(picked_identity_keys)

                exclude_track_ids_a, exclude_identity_keys_a = get_recent_exclusions(
                    target_datetime, artist_sep, title_sep, picked_tracks, picked_identity_keys,
                )
                exclude_track_ids_b, exclude_identity_keys_b = get_recent_exclusions(
                    target_datetime, artist_sep_b, title_sep_b, picked_tracks, picked_identity_keys,
                )

                candidates_a = _landing_slot_candidates(
                    category, target_datetime, pool_override_qs, exclude_holiday_codes,
                    exclude_track_ids_a, exclude_identity_keys_a,
                    hard_exclude_track_ids, hard_exclude_identity_keys,
                    identity_cache, pool_key, active_holiday_codes, ctx.policy,
                )
                candidates_b = _landing_slot_candidates(
                    category_b, target_datetime, pool_override_qs_b, exclude_holiday_codes_b,
                    exclude_track_ids_b, exclude_identity_keys_b,
                    hard_exclude_track_ids, hard_exclude_identity_keys,
                    identity_cache, pool_key_b, active_holiday_codes, ctx.policy,
                )

                pair_result = find_matched_pair(candidates_a, candidates_b, remaining_seconds=remaining)
                if pair_result is not None:
                    # Batch-resolve BOTH chosen ids to real Track objects in
                    # one query -- never one .get() per candidate scored.
                    resolved = {
                        t.id: t for t in Track.objects.select_related("artist", "category").filter(
                            id__in=[pair_result.candidate_a.track_id, pair_result.candidate_b.track_id],
                        )
                    }
                    track_a = resolved.get(pair_result.candidate_a.track_id)
                    track_b = resolved.get(pair_result.candidate_b.track_id)
                    if track_a is not None and track_b is not None:
                        _append_pick(track_a, category, _slot_label(idx, category), idx + 1)
                        _append_pick(track_b, category_b, _slot_label(idx + 1, category_b), idx + 2)
                        diagnostics.landing_pairs += 1
                        diagnostics.landing_errors.append(pair_result.landing_error)
                        _note_landing(ctx, "pair", target_duration_seconds, accumulated_seconds, idx + 1)
                        idx += 2
                        if accumulated_seconds >= target_duration_seconds:
                            break
                        continue
                    # Resolved ids vanished between selection and lookup --
                    # fall through to the single-track fallback below.
            # No pair formed (music slot, structurally blocked, or no valid
            # pair): the single duration-aware fallback below, reusing this
            # slot's already-resolved context.
            diagnostics.landing_pair_fallbacks += 1
        track = None
        if mode == "lookahead":
            lookahead_engaged = landing_open = True
            track = _lookahead_pick(
                ctx, slots, idx, window, category, remaining, artist_sep, title_sep,
                pool_override_qs, pool_key, exclude_holiday_codes,
            )
        picked_mode = "lookahead" if track is not None else ("exact_fit" if mode == "lookahead" else mode)
        if mode == "normal" and pool_override_qs is None:
            track = _targeted_pick(ctx.policy, category, target_datetime, remaining, artist_sep, title_sep, picked_tracks,
                                   picked_identity_keys, exclude_holiday_codes, identity_cache, active_holiday_codes, airs_at)
        if track is None:
            track = _sequential_pick(category, artist_sep, title_sep, pool_override_qs, pool_key,
                                      exclude_holiday_codes, remaining, airs_at,
                                      force_fit_mode=mode in ("landing", "lookahead"))
        if track is None and category is not None and category.kind.code == "music":
            for without in _ordinary_ways(category, target_datetime, pool_override_qs, exclude_holiday_codes, active_holiday_codes):
                track = _sequential_pick(category, artist_sep, title_sep, None, ("category", category.id), without, remaining,
                                         airs_at,
                                         force_fit_mode=mode in ("landing", "lookahead"))
                if track is not None:
                    diagnostics.holiday_fallbacks += 1
                    break
        if track is None:
            base_pool = pool_override_qs if pool_override_qs is not None else _tracks_for_category(
                category, target_datetime=target_datetime,
            )
            if remaining <= DURATION_FIT_MARGIN and base_pool.exists():
                # Already landed within tolerance and nothing fits: the slot
                # is legitimately unused, not a programming problem.
                diagnostics.landed_unused_slots += 1
            else:
                diagnostics.pool_exhausted_picks += 1
                reason, counts = _why_unfilled(category, target_datetime, remaining)
                diagnostics.note_unfilled(
                    idx, category, reason, **ctx.segment, slots=len(slots), at=_airs(ctx, accumulated_seconds),
                    after_items=len(picks), remaining_seconds=round(remaining, 1), counts=counts,
                    holidays=sorted(pool_key[1]) if pool_override_qs is not None else [])
                if observer is not None:
                    observer.on_pool_exhausted(idx, category, diagnostics.unfilled)
            idx += 1
            continue
        _append_pick(track, category, _slot_label(idx, category), idx + 1)
        if picked_mode == "normal":
            diagnostics.normal_picks += 1
        elif picked_mode == "lookahead":
            diagnostics.lookahead_picks += 1
        else:
            diagnostics.exact_fit_picks += 1
        idx += 1

        if accumulated_seconds >= target_duration_seconds:
            break

    final_error = abs(target_duration_seconds - accumulated_seconds)
    if landing_open or landing_error is not None:
        if landing_open or final_error < landing_error:
            landing_error, landed_at = final_error, (idx, accumulated_seconds)
        diagnostics.landing_errors.append(landing_error)
        _note_landing(ctx, "music run", target_duration_seconds, landed_at[1], landed_at[0])
    ctx.accumulated_seconds = accumulated_seconds


def _walk_playlist_segment(ctx, items, observer=None):
    """Append every explicit playlist item, in order. A Playlist is curated:
    it is never truncated to fit a later boundary (only a Track on hold is left
    out), and its tracks seed the
    shared exclusion state for any Rotation segment that follows."""
    for item in items:
        track = item.track
        if item.track_id in ctx.held_track_ids:
            if observer is not None:
                observer.on_held(track, f"Playlist position {item.position + 1}")
            continue
        if observer is not None:
            observer.on_pick(track, f"Playlist position {item.position + 1}")
        ctx.record_pick(track, track.category)


def _segment_windows(plans, target_duration_seconds):
    """(plan, nominal_start_offset, end_offset, elapsed) per plan, in seconds
    of the accumulated build clock.

    The log's clock starts at hour start; when clock-drift recovery shortens
    the target the real start is `late` seconds into the hour, so a wall-clock
    transition at minute M sits at M*60 - late on that clock. A segment whose
    whole window ended before the real start (end <= 0) is `elapsed` and is not
    built; the final segment is never elapsed.
    """
    late = max(0.0, NOMINAL_HOUR_SECONDS - target_duration_seconds)
    windows = []
    previous_end = None
    for index, plan in enumerate(plans):
        start = plan.start_minute * 60 - late
        if index + 1 < len(plans):
            end = min(plans[index + 1].start_minute * 60 - late, target_duration_seconds)
        else:
            end = target_duration_seconds
        if previous_end is not None:
            end = max(end, previous_end)
        previous_end = end
        windows.append((plan, start, end, index + 1 < len(plans) and end <= 0))
    return windows


def _load_plan_source(plan):
    """Load a plan's slots/items and flag an empty source. Returns the
    structural-error message for an empty source, else None."""
    if plan.kind == "rotation":
        plan.slots = list(
            plan.source.slots
            .select_related("category__kind", "track", "track__category__kind", "track__artist")
            .order_by("position")
        )
        plan.held_track_ids = media_holds.held_among(slot.track_id for slot in plan.slots)
        plan.empty = all(slot.track_id in plan.held_track_ids for slot in plan.slots)
        return _empty_source_message(plan) if plan.empty else None
    plan.items = list(
        plan.source.items
        .select_related("track", "track__category", "track__artist")
        .order_by("position")
    )
    plan.held_track_ids = media_holds.held_among(item.track_id for item in plan.items)
    plan.empty = all(item.track_id in plan.held_track_ids for item in plan.items)
    return _empty_source_message(plan) if plan.empty else None


def _empty_source_message(plan):
    noun = "slots" if plan.kind == "rotation" else "items"
    why = f"only {noun} whose Tracks are on hold" if (plan.slots or plan.items) else f"no {noun}"
    return f"{plan.kind.capitalize()} '{plan.name}' has {why}."


def _plan_hour(target_date, hour, plans, target_duration_seconds, observer=None):
    """Build the combined pick list for one hour WITHOUT persisting.

    Returns (ctx, records, error). `error` is a message only when there is no
    observer (a real build must not persist anything for an unusable source);
    a preview observer instead records the problem and skips that segment.

    Applicability comes first: the segment windows are computed from the start
    minutes alone, and a segment whose whole window elapsed before a late start
    is never loaded or validated, so an empty source there cannot fail the build.
    """
    windows = _segment_windows(plans, target_duration_seconds)
    for plan, _nominal_start, _end, elapsed in windows:
        plan.elapsed = elapsed
        if elapsed:
            continue
        message = _load_plan_source(plan)
        if plan.empty:
            if observer is None:
                return None, None, message
            observer.on_empty_source(plan)

    ctx = _new_hour_context(target_date, hour, target_duration_seconds)
    # A partial-hour schedule begins after an intentional continuation
    # prefix. Seed the build clock at the first non-elapsed transition so
    # generated LogItems retain their true wall-clock eligibility boundary.
    # When clock-drift recovery starts after that transition, nominal_start
    # is negative and the build correctly begins immediately at offset zero.
    first_applicable = next(
        ((plan, nominal_start) for plan, nominal_start, _end, elapsed in windows
         if not elapsed and not plan.empty),
        None,
    )
    first_applicable_start = first_applicable[1] if first_applicable else 0.0
    ctx.accumulated_seconds = max(0.0, first_applicable_start)
    if plans and plans[0].start_minute > 0 and first_applicable:
        # `_segment_windows` uses a build-relative clock when an upcoming
        # hour is projected to start late. Keep selection on that clock, but
        # shift persisted timestamps back onto the real wall-clock transition:
        # a 11:30 takeover remains 11:30 whether the projected start is 11:05
        # or 11:40. If that segment is wholly elapsed, use the next applicable
        # segment's own transition instead. This timestamp is also the durable
        # no-early-play eligibility boundary for the approved partial log.
        first_plan, _nominal_start = first_applicable
        ctx.scheduled_time_offset_seconds = max(
            0.0,
            first_plan.start_minute * 60 - ctx.accumulated_seconds,
        )
    records = []
    for plan, nominal_start, end, elapsed in windows:
        record = {
            "start_minute": plan.start_minute,
            "start_time": f"{hour:02d}:{plan.start_minute:02d}",
            "origin": plan.origin,
            "source": plan.kind,
            "source_name": plan.name,
            "block_id": plan.block_id,
            "nominal_start_seconds": nominal_start,
            "end_boundary_seconds": end,
            "elapsed_before_start": elapsed,
            "actual_start_seconds": None,
            "actual_end_seconds": None,
            "delay_seconds": 0.0,
            "items": 0,
        }
        records.append(record)
        if elapsed or plan.empty:
            continue
        before = len(ctx.picks)
        record["actual_start_seconds"] = ctx.accumulated_seconds
        # A segment that begins after its nominal start (an earlier explicit
        # Playlist or a track that ran past the boundary) is delayed, never
        # skipped and never hard-cut.
        record["delay_seconds"] = max(0.0, ctx.accumulated_seconds - max(nominal_start, 0.0))
        ctx.held_track_ids = plan.held_track_ids
        landings = len(ctx.diagnostics.landings)
        late = ctx.diagnostics.late_offset_seconds
        ctx.segment = {"source": plan.kind, "source_name": plan.name, "source_id": plan.source.pk, "segment_start": record["start_time"],
                       "segment_end": timezone.localtime(ctx.target_datetime + timedelta(seconds=end + late)).strftime("%H:%M")}
        ctx.segment_began = ctx.accumulated_seconds
        if plan.kind == "rotation":
            _walk_rotation_segment(ctx, plan.slots, end, observer)
        else:
            _walk_playlist_segment(ctx, plan.items, observer)
        ctx.picks, ctx.accumulated_seconds = fill_remaining_hour(
            ctx.picks, ctx.accumulated_seconds, ctx.target_datetime,
            active_holiday_codes=ctx.active_holiday_codes,
            daily_shares=ctx.daily_shares,
            identity_cache=ctx.identity_cache,
            target_duration_seconds=end,
            scheduled_time_offset_seconds=ctx.scheduled_time_offset_seconds,
            policy=ctx.policy,
        )
        ctx.resync_from_picks()
        record["actual_end_seconds"] = ctx.accumulated_seconds
        for landing in ctx.diagnostics.landings[landings:]:
            landing["error_with_filler_seconds"] = round(ctx.accumulated_seconds - end, 1)
        record["items"] = len(ctx.picks) - before
        # 2.1-B Release B provenance: which segment produced each pick.
        for pick in ctx.picks[before:]:
            pick.setdefault("segment_minute", plan.start_minute)
    _count_new_music(ctx)
    for pick in ctx.picks:
        if how := pick.get("relaxed"):
            ctx.diagnostics.relaxed_picks += 1
            ctx.diagnostics.note(ctx.diagnostics.relaxed, {
                "slot": pick.get("slot"), "category": pick["category"].name if pick["category"] else None, "how": how,
                "at": timezone.localtime(pick["scheduled_time"]).strftime("%H:%M:%S")})
    return ctx, records, None


def _count_new_music(ctx):
    for pick in ctx.picks:
        how = pick.get("preference")
        if how == rotation_policy.TARGETED:
            ctx.diagnostics.promoted_picks += 1
        elif how == rotation_policy.WEIGHTED:
            ctx.diagnostics.preferred_picks += 1
        elif _was_new(ctx.policy, pick):
            ctx.diagnostics.ordinary_new_picks += 1


def _was_new(policy, pick):
    """Whether the Track is new music of the pick's category when it airs, preferred or not. False while promotion is off."""
    return bool(policy.promotion and pick["category"] is not None
                and policy.promotion.is_new(pick["track"].pk, pick["category"].pk, pick["scheduled_time"]))


def landing_text(landing):
    def missed(seconds):
        return f"{abs(seconds):.1f} s {'late' if seconds > 0 else 'early'}"
    text = (f"{landing['source']} '{landing['source_name']}': the music up to slot {landing['slot']} was to end at "
            f"{landing['segment_end']} and ended {missed(landing['error_seconds'])} (tolerance {landing['tolerance_seconds']} s)")
    final = landing.get("error_with_filler_seconds")
    return text if final is None or final == landing["error_seconds"] else f"{text}; with what followed, {missed(final)}"


def _emit_selection_diagnostics(ctx, records, profile=None):
    target_date, hour, diagnostics = ctx.target_date, ctx.hour, ctx.diagnostics
    # Monitoring philosophy (1.1 follow-up): Monitoring tells the
    # operator when the scheduler needs attention; ordinary application
    # logs explain what it did. The full diagnostic payload is always
    # printed (visible in the systemd journal for engineering/debug
    # purposes) -- only an ABNORMAL build additionally raises a
    # Monitoring/SystemEvent. See SelectionDiagnostics.needs_operator_
    # attention's docstring for the exact predicate and why the other
    # candidate conditions from the review are deliberately not
    # duplicated here (they already have their own separate visibility,
    # or would require a large schema change to instrument).
    diagnostics_detail = {"date": target_date.isoformat(), "hour": hour,
                          "schedule_profile": {"id": str(profile.pk), "name": profile.name} if profile is not None else None,
                          **diagnostics.as_detail()}
    if len(records) > 1:
        diagnostics_detail["segments"] = [
            {
                "start": record["start_time"], "source": f"{record['source']}:{record['source_name']}",
                "delay_seconds": round(record["delay_seconds"], 1),
                "elapsed_before_start": record["elapsed_before_start"], "items": record["items"],
            }
            for record in records
        ]
    if diagnostics.needs_operator_attention():
        reasons = []
        if diagnostics.pool_exhausted_picks > 0:
            reasons += [f"Hour {hour:02d}:00, slot {u['slot']} ({u['category'] or 'no category'}): {u['reason']}"
                        for u in diagnostics.unfilled]
            if (more := diagnostics.pool_exhausted_picks - len(diagnostics.unfilled)) > 0:
                reasons.append(f"and {more} more slot(s) left empty")
        missed = [landing for landing in diagnostics.landings if abs(landing["error_seconds"]) > DURATION_FIT_MARGIN]
        reasons += [f"Hour {hour:02d}:00, {landing_text(landing)}" for landing in missed]
        if not missed and diagnostics.landing_errors and max(diagnostics.landing_errors) > DURATION_FIT_MARGIN:
            reasons.append(
                f"worst landing error {max(diagnostics.landing_errors):.1f}s exceeds "
                f"the {DURATION_FIT_MARGIN}s fit tolerance"
            )
        print(f"  Hour log selection needs attention for {target_date} {hour:02d}:00:", diagnostics_detail)
        emit_event(
            category="library", level="warning", title=ATTENTION_TITLE,
            detail={**diagnostics_detail, "reasons": reasons},
            dedupe_key=f"library|selection-diagnostics|{target_date.isoformat()}|{hour}",
        )
    else:
        print(f"  Hour log selection diagnostics for {target_date} {hour:02d}:00 (healthy, no monitoring event needed):", diagnostics_detail)


def _build_hour_from_plans(target_date, hour, plans, target_duration_seconds, schedule_profile, origin=None):
    """Plan every segment, then persist the hour exactly ONCE. `origin` is
    the roadmap 2.27 LogItem provenance for picks that don't carry their own
    (None = unknown)."""
    new_music.sweep_quietly()
    ctx, records, error = _plan_hour(target_date, hour, plans, target_duration_seconds)
    if error:
        return None, error
    if len(records) > 1:
        print(f"  Hour log segments for {target_date} {hour:02d}:00:", [
            {k: (round(v, 1) if isinstance(v, float) else v) for k, v in record.items()
             if k in ("start_time", "source", "source_name", "delay_seconds", "elapsed_before_start", "items")}
            for record in records
        ])
    if ctx.rotation_walked:
        _emit_selection_diagnostics(ctx, records, schedule_profile)
    return _persist_log(target_date, hour, ctx.picks, schedule_profile=schedule_profile, origin=origin,
                        segment_plan=segment_plan_for(plans))


def segment_plan_for(plans):
    """The persisted program provenance of one hour build (2.1-B Release B).

    Only the sources actually selected for the hour are recorded, as built;
    nothing is re-derived later from the (editable) schedule."""
    return [{"minute": plan.start_minute, "kind": plan.kind, "id": plan.source.pk, "name": plan.name,
             "block_id": plan.block_id, "origin": plan.origin, "elapsed": bool(plan.elapsed)}
            for plan in plans]


def _build_from_rotation(target_date, hour, rotation, target_duration_seconds=NOMINAL_HOUR_SECONDS,
                         schedule_profile=None):
    return _build_hour_from_plans(
        target_date, hour, [_plan_for_rotation(rotation)], target_duration_seconds, schedule_profile,
    )


def _build_from_playlist(target_date, hour, playlist, target_duration_seconds=NOMINAL_HOUR_SECONDS,
                         schedule_profile=None):
    return _build_hour_from_plans(
        target_date, hour, [_plan_for_playlist(playlist)], target_duration_seconds, schedule_profile,
    )


def _provenance(pick) -> dict:
    """What a LogItem keeps of how its Track was drawn: the new-music preference, for this Track only."""
    how = pick.get("preference") or None
    return {"new_music_selection": how, "new_music_selection_track_id": pick["track"].pk if how else None}


def _persist_log(target_date, hour, picks, schedule_profile=None, origin=None, segment_plan=None):
    """Delete-then-recreate is only safe as one atomic unit -- an
    exception (or a concurrent process crash) between the delete and the
    bulk_create used to be able to leave an hour with NO PlaylistLog row
    at all, a state _install_built_hour/_ensure_log_building have no
    recovery path for short of the next AUTO_BUILD_CHECK_SECONDS tick
    rebuilding from scratch. Wrapping in transaction.atomic() makes the
    whole delete+create+bulk_create sequence all-or-nothing.

    `schedule_profile` is the profile this build actually resolved under
    (captured once by build_hour_log); it is recorded as the log's
    provenance. None (a build not driven by schedule resolution, e.g. "play
    this playlist now") records NULL -- never a guess at the active profile.

    `segment_plan` (2.1-B Release B) is the hour's program provenance; each
    pick's "segment_minute" names the entry that produced it. A caller without
    one records NULL, which scheduled recording treats as unattributed."""
    with transaction.atomic():
        PlaylistLog.objects.filter(date=target_date, hour=hour).delete()

        log = PlaylistLog.objects.create(
            date=target_date,
            hour=hour,
            status="draft",
            schedule_profile=schedule_profile,
            segment_plan=segment_plan,
        )

        log_items = [
            LogItem(
                playlist_log=log,
                position=pick["position"],
                scheduled_time=pick["scheduled_time"],
                track=pick["track"],
                track_title=pick["track"].title,
                track_artist=pick["track"].artist.name if pick["track"].artist_id else "",
                category=pick["category"],
                origin=pick.get("origin", origin),
                segment_minute=pick.get("segment_minute") if segment_plan is not None else None,
                **_provenance(pick),
            )
            for pick in picks
        ]
        LogItem.objects.bulk_create(log_items)
    return log, None


def append_fill_items(log, picks, start_position):
    """Persist new LogItems appended to an *already-existing* PlaylistLog,
    starting at `start_position` — unlike _persist_log, this does not
    touch any existing items. Used to extend a log that's already
    approved and live/currently-playing (see engine.py's async live-fill
    worker), where deleting and recreating everything would discard real
    played_at history driving recency avoidance.

    Wrapped in transaction.atomic() so a caller can rely on "either all
    of `picks` landed in the DB, or none did" -- the engine's install
    callback must not extend self.log_items in memory unless this
    fully succeeded."""
    with transaction.atomic():
        log_items = [
            LogItem(
                playlist_log=log,
                position=start_position + i,
                scheduled_time=pick["scheduled_time"],
                track=pick["track"],
                track_title=pick["track"].title,
                track_artist=pick["track"].artist.name if pick["track"].artist_id else "",
                category=pick["category"],
                origin=LogItem.ORIGIN_LIVE_FILL,
                **_provenance(pick),
            )
            for i, pick in enumerate(picks)
        ]
        LogItem.objects.bulk_create(log_items)
    return log_items


def build_hour_log(target_date, hour, target_duration_seconds=NOMINAL_HOUR_SECONDS, schedule_profile=None):
    """Build (and persist as a draft) the log for one hour. The schedule
    profile is captured exactly once here -- the supplied concrete profile,
    else the active profile -- then used for both resolution and the
    persisted provenance, so a concurrent active-profile change can never
    make one build resolve under one profile and record another.

    The hour's effective schedule segments (3.1C minute transitions) are
    resolved once for that profile and built into ONE combined pick list that
    is persisted ONCE as the hour's single PlaylistLog. A partial hour seeds
    its build clock at the first transition; an hour with no schedule rows
    remains unbuildable. The legacy exact-hour helper
    `resolve_schedule_block` remains available to compatibility callers but
    is not used for this build."""
    profile = schedule_profile if schedule_profile is not None else get_active_schedule_profile()
    segments = resolve_schedule_segments(target_date, hour, profile)
    if not segments:
        return None, "No schedule block for this hour."
    if any(not (s.block.playlist_id or s.block.rotation_id) for s in segments):
        return None, "ScheduleBlock has neither rotation nor playlist."
    return _build_hour_from_plans(
        target_date, hour, [_plan_for_segment(segment) for segment in segments],
        target_duration_seconds, profile, origin=LogItem.ORIGIN_GENERATED_SCHEDULE,
    )


@contextmanager
def _advisory_lock_for_hour(target_date, hour):
    """Non-blocking Postgres advisory lock keyed by (target_date, hour),
    serializing every LIVE build_hour_log call across all processes --
    the engine's async worker, force_next_hour, api_log_build. Uses the
    native two-integer form (pg_try_advisory_lock(key1, key2)) rather
    than hashing a string key, avoiding even the theoretical 32-bit
    hash-collision false-contention risk of hashtext(). Session-scoped
    to this DB connection -- acquire/release happen on the same
    connection since both run inside one `with` block. Yields True if
    acquired, False if contended (caller must check and bail out
    without proceeding)."""
    key1, key2 = target_date.toordinal(), hour
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_lock(%s, %s)", [key1, key2])
        acquired = cursor.fetchone()[0]
    try:
        yield acquired
    finally:
        if acquired:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_unlock(%s, %s)", [key1, key2])


# Distinct sentinel: "someone else is handling it, retry later" -- not
# a genuine build failure. Callers must not log/alert on this the same
# way as a real error string from build_hour_log itself.
LOCK_CONTENDED = "lock_contention"


def build_and_approve_hour_log_locked(target_date, hour, target_duration_seconds=NOMINAL_HOUR_SECONDS):
    """Engine auto-build semantics: skip rebuilding if an approved log
    already exists; otherwise build + approve, holding the advisory
    lock for the WHOLE persist-then-approve sequence so a concurrent
    builder (a different process) can't delete this row between
    persist and approve -- releasing the lock right after persisting
    and approving separately as a caller-side step would reopen the
    exact same race just one line later. For "ensure this hour is on
    air" callers only: the engine's async build worker and the manual
    force_next_hour command. NOT for admin rebuild-on-demand behavior
    (see build_hour_log_for_admin) -- that has different semantics
    (always rebuilds, never auto-approves) that this would silently
    break.

    `target_duration_seconds` defaults to a full nominal hour; the
    engine's async build worker passes a shorter computed target when
    clock-drift recovery projects the upcoming hour will actually start
    late (see engine.py's _project_upcoming_hour_start). Only applied
    when this call actually builds -- the "existing approved log" fast
    path returns whatever was already built/approved, target unchanged,
    since re-targeting an already-approved log isn't this function's job."""
    with _advisory_lock_for_hour(target_date, hour) as acquired:
        if not acquired:
            return None, LOCK_CONTENDED
        existing = PlaylistLog.objects.filter(date=target_date, hour=hour, status="approved").first()
        if existing:
            return existing, None
        log, error = build_hour_log(target_date, hour, target_duration_seconds=target_duration_seconds)
        if error:
            return log, error
        log.status = "approved"
        log.save(update_fields=["status"])
        return log, None


def build_hour_log_for_admin(target_date, hour, target_duration_seconds=NOMINAL_HOUR_SECONDS):
    """api_log_build's semantics: ALWAYS rebuilds -- matches the
    existing admin behavior exactly (_persist_log's delete-then-
    recreate replaces whatever was there, draft or approved) -- and
    does NOT auto-approve, leaving the result as a draft for human
    review, same as today. Only adds cross-process serialization on
    top of the existing behavior, so a concurrent engine auto-build for
    the same hour can't race it.

    Known, pre-existing caveat (not introduced by this lock): if this
    creates a draft for an hour the engine is also trying to
    auto-build, and the draft is never approved, the engine's own
    auto-build will find no *approved* row and will delete-and-rebuild
    this hour on its own the next time it checks -- same "approved
    existence only" semantics as before, just lock-serialized instead
    of racing. "Draft for human review" is not itself protection from
    the engine's auto-build."""
    with _advisory_lock_for_hour(target_date, hour) as acquired:
        if not acquired:
            return None, LOCK_CONTENDED
        return build_hour_log(target_date, hour, target_duration_seconds=target_duration_seconds)


def _describe_track_issues(track, prefix, issues):
    label = f"{track.artist.name if track.artist_id else 'Unknown'} - {track.title}"
    if not track.duration_seconds:
        issues.append({"severity": "error", "message": f"{prefix}: '{label}' has no duration set — likely never analyzed."})
    elif track.next_start_seconds is None:
        issues.append({"severity": "warning", "message": f"{prefix}: '{label}' has no next-start (cue) point — will play full length with no auto-mix."})
    if not track.waveform_path:
        issues.append({"severity": "warning", "message": f"{prefix}: '{label}' has no waveform on file."})
    if not track.ready2air:
        issues.append({"severity": "warning", "message": f"{prefix}: '{label}' is not marked ready2air."})


class _PreviewObserver:
    """Collects the structural findings the preview reports while the REAL
    segment builder (`_plan_hour`) walks the hour without persisting."""

    def __init__(self, target_datetime):
        self.target_datetime = target_datetime
        self.issues = []

    def on_pick(self, track, label):
        _describe_track_issues(track, label, self.issues)

    def on_empty_source(self, plan):
        self.issues.append({"severity": "error", "message": _empty_source_message(plan)})

    def on_held(self, track, label):
        name = f"{track.artist.name if track.artist_id else 'Unknown'} - {track.title}"
        self.issues.append({"severity": "warning", "message": f"{label}: '{name}' is on hold and is left out."})

    def on_pool_exhausted(self, idx, category, unfilled):
        reason = next((u["reason"] for u in reversed(unfilled) if u["slot"] == idx + 1), "nothing could be chosen")
        name = f"category '{category.name}'" if category else "no category"
        self.issues.append({"severity": "error" if "fits" not in reason else "warning",
                            "message": f"Slot {idx + 1}: {name} left this slot empty: {reason}."})


def _segment_record_for_api(record):
    rounded = {}
    for key, value in record.items():
        rounded[key] = round(value, 1) if isinstance(value, float) else value
    return rounded


def _selection_for_api(policy, pick):
    """What counted for this Track when it was drawn (rotation_policy), without the boost of a holiday. ``new_music`` is whether it is
    new when it airs; ``preference`` whether and how that helped it: "targeted", "weighted" or ""."""
    track = pick["track"]
    base, rest, novelty, _new = rotation_policy.factors(policy, track.rotation_weight, 0, track.last_played_at, now=timezone.now())
    return {"rotation_weight": track.rotation_weight, "weight": round(base, 2), "since_played": round(rest, 2),
            "novelty": round(novelty, 2), "new_music": _was_new(policy, pick), "preference": pick.get("preference") or ""}


def preview_hour_log(target_date, hour, target_duration_seconds=NOMINAL_HOUR_SECONDS, schedule_profile=None):
    """Read-only dry run of the real hour build, for health-checking a
    rotation or playlist without touching PlaylistLog/LogItem at all -- never
    persists anything, so it can never disturb a real (possibly already-on-air)
    log for this date and hour.

    It resolves the same ordered schedule segments for the same captured
    profile and walks them with the same segment builder (`_plan_hour`) that
    `build_hour_log` uses, so a minute-detailed hour is previewed as one
    combined hour with the same carried selection state, boundary landing and
    delay semantics. Category slots still use weighted random selection, so the
    exact tracks picked here won't necessarily match a real build (or what
    actually aired) -- this is for surfacing structural problems (empty
    categories, missing analysis, an under-filled hour), not for previewing an
    exact future log. `segments` lists every evaluated schedule segment; the
    single-source `source`/`source_name` fields are kept (a hyphenated
    sequence of names for a minute-detailed hour).
    """
    issues = []
    profile = schedule_profile if schedule_profile is not None else get_active_schedule_profile()
    segments = resolve_schedule_segments(target_date, hour, profile)
    if not segments:
        issues.append({"severity": "error", "message": f"No schedule block covers {target_date} hour {hour}."})
        return {
            "date": target_date.isoformat(), "hour": hour, "source": None,
            "source_name": None, "items": [], "issues": issues, "total_seconds": 0,
            "segments": [],
        }, None
    if any(not (segment.block.playlist_id or segment.block.rotation_id) for segment in segments):
        issues.append({"severity": "error", "message": "Schedule block has neither rotation nor playlist configured."})
        return {
            "date": target_date.isoformat(), "hour": hour, "source": None,
            "source_name": None, "items": [], "issues": issues, "total_seconds": 0,
            "segments": [],
        }, None

    plans = [_plan_for_segment(segment) for segment in segments]
    observer = _PreviewObserver(timezone.make_aware(datetime.combine(target_date, time(hour, 0))))
    ctx, records, _error = _plan_hour(target_date, hour, plans, target_duration_seconds, observer)
    issues.extend(observer.issues)
    picks, accumulated_seconds = ctx.picks, ctx.accumulated_seconds

    if any(not (plan.empty or plan.elapsed) for plan in plans):
        shortfall = target_duration_seconds - accumulated_seconds
        if shortfall > DURATION_FIT_MARGIN:
            issues.append({
                "severity": "warning",
                "message": f"Hour only {int(accumulated_seconds)}s of {int(target_duration_seconds)}s filled ({int(shortfall)}s short) — filler category may also be exhausted.",
            })
        elif accumulated_seconds - target_duration_seconds > 300:
            issues.append({
                "severity": "warning",
                "message": f"Hour overshoots by {int(accumulated_seconds - target_duration_seconds)}s.",
            })
    for record in records:
        if record["delay_seconds"] > DURATION_FIT_MARGIN:
            issues.append({
                "severity": "warning",
                "message": f"Segment {record['start_time']} ({record['source']} '{record['source_name']}') starts "
                           f"{int(record['delay_seconds'])}s after its scheduled time because earlier programming ran long.",
            })

    seen_counts = {}
    for p in picks:
        seen_counts[p["track"].id] = seen_counts.get(p["track"].id, 0) + 1
    flagged_dupes = set()
    for p in picks:
        tid = p["track"].id
        if seen_counts[tid] > 1 and tid not in flagged_dupes:
            flagged_dupes.add(tid)
            t = p["track"]
            issues.append({
                "severity": "warning",
                "message": f"'{t.artist.name if t.artist_id else 'Unknown'} - {t.title}' is scheduled {seen_counts[tid]} times in this hour.",
            })

    kinds = {plan.kind for plan in plans}
    result = {
        "date": target_date.isoformat(),
        "hour": hour,
        "continuation_until_minute": plans[0].start_minute if plans[0].start_minute > 0 else None,
        "source": plans[0].kind if len(plans) == 1 else (kinds.pop() if len(kinds) == 1 else "mixed"),
        "source_name": " → ".join(plan.name for plan in plans),
        "total_seconds": accumulated_seconds,
        "issues": issues,
        "segments": [_segment_record_for_api(record) for record in records],
        "items": [
            {
                "position": p["position"],
                "scheduled_time": p["scheduled_time"].isoformat(),
                "track_id": p["track"].id,
                "title": p["track"].title,
                "artist": p["track"].artist.name if p["track"].artist_id else "",
                "category": p["category"].code if p["category"] else "",
                "duration": effective_airtime_seconds(p["track"]),
                "selection": _selection_for_api(ctx.policy, p),
            }
            for p in picks
        ],
    }
    return result, None
