"""How likely a Track is to be chosen (roadmap 2.8-A; docs/ROTATION_WEIGHTS.md).

    effective weight = (multiplier of the stored weight + holiday boost)
                       x (1 + ln(1 + hours since it last played))
                       x (never-played factor, or long-dormant factor, or 1)
                       x (new-music factor, or 1)

``weight`` and ``weight_sql`` are the only two places with this formula: the scheduler draws in SQL from a whole pool, and scores
candidates in Python where it also looks at their length. They must agree; ``test_rotation_policy`` compares them on real rows.

``load`` reads the operator's settings once. One log build keeps what it returned, so a setting that changes meanwhile takes
effect at the next build and never within one."""
import math
from dataclasses import dataclass, field
from datetime import timedelta

from django.utils import timezone

#: Never played counts as idle this long, and a played Track is long-dormant after it.
DORMANT_DAYS = 365
LEVELS = range(6)

DEFAULT_MULTIPLIERS = (0.25, 0.5, 1.0, 1.5, 3.0, 6.0)
DEFAULT_RECENCY = {"never_played_factor": 3.0, "dormant_factor": 2.0}
#: What every release before r0198 did: (weight + 1), here relative to weight 2, and 2x for never played or long dormant.
LEGACY_MULTIPLIERS = tuple((level + 1) / 3 for level in LEVELS)
LEGACY_RECENCY = {"never_played_factor": 2.0, "dormant_factor": 2.0}

DISABLED, WEIGHTED, TARGETED = "disabled", "weighted", "targeted"
#: The promotional share of a category is measured over this many days.
SHARE_DAYS = 7


@dataclass(frozen=True)
class SelectionPolicy:
    """The settings one build works with."""
    multipliers: tuple = DEFAULT_MULTIPLIERS
    never_played: float = DEFAULT_RECENCY["never_played_factor"]
    dormant: float = DEFAULT_RECENCY["dormant_factor"]
    new_music: float = 6.0
    promotion: "Promotion | None" = None

    @property
    def holiday_step(self) -> float:
        """What one point of a Holiday's weight boost adds. A point was one step of the former scale, a third of the neutral
        weight, and still is."""
        return self.multipliers[2] / 3

    def boosted(self, category) -> frozenset:
        """The Tracks with the new-music factor in a slot of this category now."""
        return self.promotion.boosted(category) if self.promotion else frozenset()

    def due(self, category) -> dict:
        """Targeted exposure: the Tracks that a slot of this category should go to now, with their urgency."""
        return self.promotion.due(category) if self.promotion else {}

    def picked(self, track, category) -> None:
        if self.promotion and track is not None:
            self.promotion.picked(track.pk, category)


DEFAULT = SelectionPolicy()
LEGACY = SelectionPolicy(multipliers=LEGACY_MULTIPLIERS, never_played=LEGACY_RECENCY["never_played_factor"],
                         dormant=LEGACY_RECENCY["dormant_factor"])


# --------------------------------------------------------------------------- the formula

def factors(policy, rotation_weight, holiday_boost, last_played_at, *, now, promoted=False) -> tuple:
    """``(weight, time since played, never played or dormant, new music)``; their product is the effective weight."""
    base = policy.multipliers[min(max(rotation_weight, 0), 5)] + holiday_boost * policy.holiday_step
    limit = now - timedelta(days=DORMANT_DAYS)
    idle = max(0.0, (now - (last_played_at or limit)).total_seconds() / 3600.0)
    rest = policy.never_played if last_played_at is None else policy.dormant if last_played_at < limit else 1.0
    return base, 1 + math.log(1 + idle), rest, policy.new_music if promoted else 1.0


def weight(policy, rotation_weight, holiday_boost, last_played_at, *, now, promoted=False) -> float:
    return math.prod(factors(policy, rotation_weight, holiday_boost, last_played_at, now=now, promoted=promoted))


def weight_sql(policy, holiday_boost_sql="0", holiday_boost_params=(), promoted_ids=()) -> tuple:
    """``(expression, parameters)``: the same number for a row of ``library_track``."""
    steps = " ".join(f"WHEN {level} THEN %s::float8" for level in list(LEVELS)[:-1])
    sql = (f"(CASE GREATEST(library_track.rotation_weight, 0) {steps} ELSE %s::float8 END + ({holiday_boost_sql}) * %s::float8)"
           " * (1 + LN(1 + GREATEST(0, EXTRACT(EPOCH FROM (NOW() - COALESCE(library_track.last_played_at,"
           " NOW() - %s * INTERVAL '1 day'))) / 3600.0)))"
           " * (CASE WHEN library_track.last_played_at IS NULL THEN %s::float8"
           " WHEN library_track.last_played_at < NOW() - %s * INTERVAL '1 day' THEN %s::float8 ELSE 1 END)")
    params = [*policy.multipliers, *holiday_boost_params, policy.holiday_step, DORMANT_DAYS, policy.never_played, DORMANT_DAYS,
              policy.dormant]
    if promoted_ids:
        sql += " * (CASE WHEN library_track.id = ANY(%s) THEN %s::float8 ELSE 1 END)"
        params += [sorted(promoted_ids), policy.new_music]
    return sql, params


# --------------------------------------------------------------------------- promotion

@dataclass(frozen=True)
class Rule:
    """What applies to new music of one category."""
    window_days: int = 30
    debut_days: int = 7
    target_spins: int = 3
    target_days: int = 30
    max_share: float = 0.2


@dataclass
class NewTrack:
    """A Track within its promotion window."""
    started_at: object
    category_id: int | None
    rule: Rule
    spins: int = 0                # aired since the window began
    upcoming: int = 0             # in an approved log, not aired yet; never counted as a play

    def urgency(self, now) -> float:
        """0: nothing is owed now. A Track is owed its debut from the start, and each further spin in even steps of the target
        period; the more overdue, the more urgent."""
        rule, credited = self.rule, self.spins + self.upcoming
        elapsed = max(0.0, (now - self.started_at).total_seconds() / 86400)
        if credited >= rule.target_spins or elapsed >= rule.target_days:
            return 0.0
        if not credited:
            return 1 + 3 * min(elapsed / rule.debut_days, 2.0)
        behind = elapsed / rule.target_days - credited / rule.target_spins
        return 1 + 3 * behind if behind >= 0 else 0.0


@dataclass
class Promotion:
    """New music during one build: what each Track has had, and how much of each category's slots it already took."""
    mode: str
    now: object
    rules: dict                                     # category id -> Rule; no entry: no promotion in that category
    tracks: dict = field(default_factory=dict)      # Track id -> NewTrack
    slots: dict = field(default_factory=dict)       # category id -> [slots, slots with new music], the last SHARE_DAYS

    def has_room(self, category) -> bool:
        rule = self.rules.get(getattr(category, "pk", None))
        if rule is None:
            return False
        slots, promoted = self.slots.get(category.pk, (0, 0))
        return promoted + 1 <= rule.max_share * (slots + 1)

    def boosted(self, category) -> frozenset:
        if not self.tracks or not self.has_room(category):
            return frozenset()
        if self.mode == TARGETED:
            return frozenset(self._due())
        return frozenset(self.tracks)

    def due(self, category) -> dict:
        return self._due() if self.mode == TARGETED and self.tracks and self.has_room(category) else {}

    def _due(self) -> dict:
        return {pk: urgency for pk, track in self.tracks.items() if (urgency := track.urgency(self.now)) > 0}

    def picked(self, track_id, category) -> None:
        new = self.tracks.get(track_id)
        if new is not None:
            new.upcoming += 1
        if getattr(category, "pk", None) in self.rules:
            count = self.slots.setdefault(category.pk, [0, 0])
            count[0] += 1
            count[1] += new is not None


def rules(config) -> dict:
    """``{category id: Rule}`` for the music categories that take part in promotion."""
    from library.models import Category, RotationPolicyCategory

    special = {row.category_id: row for row in RotationPolicyCategory.objects.all()}
    found = {}
    for pk in Category.objects.filter(kind__code="music").values_list("pk", flat=True):
        row = special.get(pk)
        if row is not None and row.excluded:
            continue
        spins = row.target_spins if row is not None and row.target_spins is not None else config.target_spins
        share = row.max_share if row is not None and row.max_share is not None else config.max_share
        found[pk] = Rule(config.window_days, config.debut_days, spins, config.target_days, share / 100)
    return found


def load(*, building=None, now=None) -> SelectionPolicy:
    """The settings as they are now. ``building`` is the ``(date, hour)`` whose log is about to be replaced: what that log holds
    does not count."""
    from library.models import RotationPolicy

    config = RotationPolicy.load_or_default()
    promotion = None
    if config.promotion != DISABLED:
        promotion = promotion_state(config, now or timezone.now(), building)
    return SelectionPolicy(multipliers=config.multipliers, never_played=config.never_played_factor, dormant=config.dormant_factor,
                           new_music=config.new_music_factor, promotion=promotion)


def promotion_state(config, now, building=None) -> Promotion:
    """What new music has had until now. Also while promotion is off, for the reports."""
    from django.db.models import Count, Q

    from library.models import LogItem
    from library.services import new_music

    by_category = rules(config)
    result = Promotion(config.promotion, now, by_category)
    for row in new_music.active(now, config.window_days).values("track_id", "started_at", "earlier_spins", "track__category_id"):
        rule = by_category.get(row["track__category_id"])
        if rule is not None:
            result.tracks[row["track_id"]] = NewTrack(row["started_at"], row["track__category_id"], rule, row["earlier_spins"])
    if not result.tracks:
        return result
    for pk, count in new_music.spins(result.tracks, now).items():
        result.tracks[pk].spins += count
    items = LogItem.objects.filter(playlist_log__status="approved")
    if building is not None:
        items = items.exclude(playlist_log__date=building[0], playlist_log__hour=building[1])
    ids = list(result.tracks)
    for row in (items.filter(track_id__in=ids, played_at__isnull=True, scheduled_time__gte=now).order_by()
                .values("track_id").annotate(n=Count("pk"))):
        result.tracks[row["track_id"]].upcoming = row["n"]
    for row in (items.filter(category_id__in=by_category, scheduled_time__gte=now - timedelta(days=SHARE_DAYS)).order_by()
                .values("category_id").annotate(n=Count("pk"), new=Count("pk", filter=Q(track_id__in=ids)))):
        result.slots[row["category_id"]] = [row["n"], row["new"]]
    return result
