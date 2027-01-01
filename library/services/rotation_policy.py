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

DISABLED, WEIGHTED, TARGETED, HYBRID = "disabled", "weighted", "targeted", "hybrid"
#: Hybrid does what both others do, in this order and within one share: a slot first goes to a Track that is owed a play, as with
#: targeted exposure. If there is none, or none that may play there, all new music is preferred in its draw, as with the weighted
#: preference, also when it has reached its target or the target period is over, until its window ends.
TARGETING, WEIGHTING = frozenset({TARGETED, HYBRID}), frozenset({WEIGHTED, HYBRID})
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

    def boosted(self, category, at=None) -> frozenset:
        """The Tracks with the new-music factor in a slot of this category that airs at ``at`` (or now)."""
        return self.promotion.boosted(category, at) if self.promotion else frozenset()

    def due(self, category, at=None) -> dict:
        """Targeted exposure: the Tracks that such a slot should go to, with their urgency."""
        return self.promotion.due(category, at) if self.promotion else {}

    def picked(self, track, category, at=None) -> None:
        if self.promotion and track is not None:
            self.promotion.picked(track.pk, category, at)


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
    """What applies to new music in the slots of one category."""
    window_days: int = 30
    debut_days: int = 7
    target_spins: int = 3
    target_days: int = 30
    max_share: float = 0.2


@dataclass
class Entitlement:
    """The promotion of one recording. Its copies and the parts of a split share one (library.services.new_music)."""
    started_at: object
    ended_at: object = None                             # by an operator
    spins: int = 0                                      # aired since the window began, within the target period
    upcoming: list = field(default_factory=list)        # when it is in an approved log and has not aired; never counted as a play

    def day(self, at) -> float:
        return max(0.0, (at - self.started_at).total_seconds() / 86400)

    def is_new(self, at, rule) -> bool:
        """From the beginning of the window, and until it is over or was ended. What aired before was not new music."""
        return self.started_at <= at and self.day(at) < rule.window_days and (self.ended_at is None or at < self.ended_at)

    def in_time(self, days) -> int:
        """Upcoming occurrences within so many days from the beginning."""
        return sum(self.day(when) <= days for when in self.upcoming)

    def credited(self, rule) -> int:
        """Towards the target: what aired, and what is scheduled before the target period ends."""
        return self.spins + self.in_time(rule.target_days)

    def urgency(self, rule, at) -> float:
        """How much a slot at ``at`` is owed; 0: not at all. The first play is owed from the start, and each further one in even
        steps of the target period; the more overdue, the more urgent. A first play that is only scheduled for after its
        deadline does not meet that deadline, so an earlier slot is still owed, also if the number of plays is already planned;
        once the deadline has passed, what is scheduled is enough."""
        elapsed, credited = self.day(at), self.credited(rule)
        if not self.is_new(at, rule) or elapsed >= rule.target_days:
            return 0.0
        if not self.spins and not self.in_time(rule.debut_days) and (elapsed <= rule.debut_days or not credited):
            return 1 + 3 * min(elapsed / rule.debut_days, 2.0)
        if credited >= rule.target_spins:
            return 0.0
        behind = elapsed / rule.target_days - credited / rule.target_spins
        return 1 + 3 * behind if behind >= 0 else 0.0


@dataclass
class Promotion:
    """New music during one build: what each recording has had, and how much of each category's slots it already took.

    Only a category with a Rule promotes, and only its own members, primary or additional. Of the Tracks that share an
    entitlement, one at a time is preferred in a category (``bearers``), and a play of any of them counts for all."""
    mode: str
    now: object
    rules: dict                                         # category id -> Rule; no entry: no promotion in that category
    tracks: dict = field(default_factory=dict)          # Track id -> Entitlement
    members: dict = field(default_factory=dict)         # category id -> the new Tracks that belong to it
    bearers: dict = field(default_factory=dict)         # category id -> those of them that may be preferred
    slots: dict = field(default_factory=dict)           # category id -> [slots, slots with new music], the last SHARE_DAYS

    def has_room(self, category_id) -> bool:
        rule = self.rules.get(category_id)
        slots, promoted = self.slots.get(category_id, (0, 0))
        return rule is not None and promoted + 1 <= rule.max_share * (slots + 1)

    def time(self, at):
        """Nothing airs before now, whatever hour is built."""
        return max(at or self.now, self.now)

    def is_new(self, track_id, category_id, at=None) -> bool:
        rule = self.rules.get(category_id)
        return rule is not None and track_id in self.members.get(category_id, ()) and self.tracks[track_id].is_new(self.time(at), rule)

    def boosted(self, category, at=None) -> frozenset:
        """The Tracks that a slot of this category prefers if it airs at ``at``."""
        pk = getattr(category, "pk", None)
        if self.mode == TARGETED:
            return frozenset(self.due(category, at))
        if self.mode not in WEIGHTING or not self.has_room(pk):
            return frozenset()
        return frozenset(track for track in self.bearers.get(pk, ()) if self.tracks[track].is_new(self.time(at), self.rules[pk]))

    def due(self, category, at=None) -> dict:
        pk = getattr(category, "pk", None)
        if self.mode not in TARGETING or not self.has_room(pk):
            return {}
        at, rule = self.time(at), self.rules[pk]
        return {track: urgency for track in self.bearers.get(pk, ()) if (urgency := self.tracks[track].urgency(rule, at)) > 0}

    def picked(self, track_id, category, at=None) -> None:
        category_id, at = getattr(category, "pk", None), self.time(at)
        if category_id in self.rules:
            count = self.slots.setdefault(category_id, [0, 0])
            count[0] += 1
            count[1] += self.is_new(track_id, category_id, at)
        if track_id in self.tracks:
            self.tracks[track_id].upcoming.append(at)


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


def factors_of(config) -> dict:
    """The factors of the stored settings. Django Admin refuses a wrong one; one that got there otherwise counts as its default,
    so that no Track's effective weight is ever zero, negative or not a number."""
    def usable(value, default):
        return value if isinstance(value, (int, float)) and math.isfinite(value) and 0 < value <= 1e6 else default
    return {"multipliers": tuple(usable(value, default) for value, default in zip(config.multipliers, DEFAULT_MULTIPLIERS)),
            "never_played": usable(config.never_played_factor, SelectionPolicy.never_played),
            "dormant": usable(config.dormant_factor, SelectionPolicy.dormant),
            "new_music": usable(config.new_music_factor, SelectionPolicy.new_music)}


def load(*, building=None, now=None, at=None) -> SelectionPolicy:
    """The settings as they are now. ``building`` is the ``(date, hour)`` whose log is about to be replaced: what that log holds
    does not count. ``at`` is when it will air."""
    from library.models import RotationPolicy

    config = RotationPolicy.load_or_default()
    promotion = None
    if config.promotion != DISABLED:
        promotion = promotion_state(config, now or timezone.now(), building, at)
    return SelectionPolicy(**factors_of(config), promotion=promotion)


def promotion_state(config, now, building=None, at=None) -> Promotion:
    """What new music has had until now, and the share of each category in the SHARE_DAYS before ``at``. Also while promotion is
    off, for the reports."""
    from django.db.models import Count, Q
    from django.db.models.functions import Coalesce

    from library.services import new_music

    result = Promotion(config.promotion, now, rules(config))
    at = result.time(at)
    # Also what was new within those days, which the share counts.
    records = new_music.records(now - timedelta(days=config.window_days + SHARE_DAYS))
    if not records:
        return result
    exposure = new_music.exposure(records, now, config.target_days, building)
    shared = {key: Entitlement(found.started_at, found.ended_at, found.spins, list(found.upcoming)) for key, found in exposure.items()}
    for record in records:
        if record["track_id"] is not None:
            result.tracks[record["track_id"]] = shared[record["entitlement"]]
    belongs, usable = new_music.categories(result.tracks), new_music.usable(result.tracks)
    taken = set()
    for record in records:                              # enrolled ones first, then in the order in which they became new
        track = record["track_id"]
        for category in belongs.get(track, ()):
            if category not in result.rules:
                continue
            result.members.setdefault(category, set()).add(track)
            if track in usable and (category, record["entitlement"]) not in taken:
                taken.add((category, record["entitlement"]))
                result.bearers.setdefault(category, set()).add(track)
    # A slot counts if it aired or still can; a missed one was nobody's.
    items = new_music.loadable(new_music.approved(building)).filter(
        category_id__in=result.rules, scheduled_time__gte=at - timedelta(days=SHARE_DAYS), scheduled_time__lt=at).filter(
        Q(played_at__isnull=False) | Q(scheduled_time__gte=now))
    for category, count in items.order_by().values_list("category_id").annotate(n=Count("pk")):
        result.slots[category] = [count, 0]
    for category, track, when in items.filter(track_id__in=list(result.tracks)).order_by().values_list(
            "category_id", "track_id", Coalesce("played_at", "scheduled_time")):
        if track in result.members.get(category, ()):
            result.slots[category][1] += result.tracks[track].is_new(when, result.rules[category])
    return result
