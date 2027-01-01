"""Reports > Category Health (docs/ROTATION_WEIGHTS.md): whether each category can do what the schedule and the new-music targets
ask of it. Read only, and computed when the page is opened.

``observed`` is what aired; ``theoretical`` is what the weights would give if every Track were free to play. The two differ by
separation, holidays, hour landings and chance."""
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import timedelta

from django.db.models import Count
from django.utils import timezone

from library.models import Category, LogItem, RecencyConfig, RotationPolicy, RotationSlot, Track
from library.services import log_builder, media_holds, rotation_policy
from monitoring.models import SystemEvent

DAYS = 30


@dataclass
class Row:
    category: object
    filed: int = 0
    off: int = 0                  # not Ready to Air
    held: int = 0
    blocked: int = 0              # at every hour of the week
    eligible: int = 0
    never_played: int = 0
    artists: set = field(default_factory=set)
    by_weight: Counter = field(default_factory=Counter)
    chance: Counter = field(default_factory=Counter)        # weight -> sum of effective weights
    plays: int = 0
    aired: Counter = field(default_factory=Counter)         # Track id -> plays
    plays_by_weight: Counter = field(default_factory=Counter)
    slots: int = 0                # rotation slots that name the category
    unfilled: int = 0
    notes: list = field(default_factory=list)


def report(*, everything=False, now=None) -> dict:
    """``everything``: also the spoken and imaging categories, not only music and those with a problem."""
    now = now or timezone.now()
    since, config = now - timedelta(days=DAYS), RotationPolicy.load_or_default()
    policy = rotation_policy.SelectionPolicy(**rotation_policy.factors_of(config))
    rows = {category.pk: Row(category) for category in Category.objects.select_related("kind")}
    extra = defaultdict(list)
    for track_id, category_id in Track.additional_categories.through.objects.values_list("track_id", "category_id"):
        extra[track_id].append(category_id)
    held = set(media_holds.current().values_list("track_id", flat=True))
    weights = {}
    for pk, primary, artist, weight, ready, last, blocked in Track.objects.order_by().values_list(
            "pk", "category_id", "artist_id", "rotation_weight", "ready2air", "last_played_at", "blocked_slots").iterator():
        weights[pk] = weight = min(weight, 5)
        for category_id in {primary, *extra.get(pk, ())} - {None}:
            row = rows[category_id]
            row.filed += 1
            if not ready:
                row.off += 1
            elif pk in held:
                row.held += 1
            elif blocked and len(set(blocked)) >= 168:
                row.blocked += 1
            else:
                row.eligible += 1
                row.never_played += last is None
                row.artists.add(artist)
                row.by_weight[weight] += 1
                row.chance[weight] += rotation_policy.weight(policy, weight, 0, last, now=now)
    for category_id, track_id, plays in (LogItem.objects.filter(played_at__gte=since, category__isnull=False).order_by()
                                         .values_list("category_id", "track_id").annotate(n=Count("pk"))):
        row = rows[category_id]
        row.plays += plays
        if track_id is not None:
            row.aired[track_id] += plays
            row.plays_by_weight[weights.get(track_id, 0)] += plays
    for category_id, slots in (RotationSlot.objects.filter(track__isnull=True, category__isnull=False).order_by()
                               .values_list("category_id").annotate(n=Count("pk"))):
        rows[category_id].slots = slots
    names = {row.category.name: row for row in rows.values()}
    for detail in SystemEvent.objects.filter(title=log_builder.ATTENTION_TITLE, created_at__gte=now - timedelta(days=7)
                                             ).order_by("-created_at").values_list("detail", flat=True)[:500]:
        for slot in (detail or {}).get("unfilled_slots") or ():
            if slot.get("category") in names:
                names[slot["category"]].unfilled += 1
    promotion, recency = rotation_policy.promotion_state(config, now), RecencyConfig.load()
    shown = [_describe(row, promotion, recency, now) for row in rows.values()]
    shown = [row for row in shown if everything or row["notes"] or row["music"] and (row["filed"] or row["slots"])]
    shown.sort(key=lambda row: (not row["notes"], not row["music"], row["name"].casefold()))
    return {"rows": shown, "days": DAYS, "config": config, "hidden": len(rows) - len(shown), "made_at": now,
            "promoting": config.promotion != rotation_policy.DISABLED}


def _describe(row, promotion, recency, now) -> dict:
    category, music = row.category, row.category.kind.code == "music"
    per_day, notes = row.plays / DAYS, []
    artist_hours = category.artist_separation if category.artist_separation is not None else recency.artist_separation
    if category.recency_mode == "proportional":
        artist_hours *= min(row.eligible / 500, 1)
    # How many artists are resting at a time, against how many there are.
    pressure = min(1.0, per_day * artist_hours / 24 / len(row.artists)) if row.artists else None
    if row.slots and not row.eligible:
        why = ("it has no Tracks" if not row.filed else f"of its {row.filed} Track(s), {row.off} are not Ready to Air, {row.held} "
               f"are on hold and {row.blocked} are blocked at every hour")
        notes.append(f"{row.slots} rotation slot(s) name this category, and nothing can play in them: {why}.")
    elif row.unfilled:
        notes.append(f"{row.unfilled} slot(s) stayed empty in the last 7 days.")
    if music and pressure is not None and pressure > 0.5:
        notes.append("Few artists for how often it plays: separation rules out more than half of them at a time.")
    new = _new_music(category.pk, per_day, promotion, now) if music else None
    if new and new["short"]:
        notes.append(new["short"])
    total_chance = sum(row.chance.values())
    return {
        "id": category.pk, "name": category.name, "code": category.code, "music": music, "kind": category.kind.name, "filed": row.filed,
        "off": row.off, "held": row.held, "blocked": row.blocked, "eligible": row.eligible, "artists": len(row.artists),
        "never_played": row.never_played, "slots": row.slots, "plays": row.plays, "per_day": round(per_day, 1),
        "unique_aired": len(row.aired), "aired_share": round(100 * len(row.aired) / row.eligible) if row.eligible else None,
        "most_plays": max(row.aired.values(), default=0), "turnover_days": round(row.eligible / per_day, 1) if per_day else None,
        "artist_hours": round(artist_hours, 1), "pressure": None if pressure is None else round(100 * pressure), "new": new,
        "notes": notes, "weights": [{
            "weight": level, "tracks": row.by_weight[level],
            "observed": round(100 * row.plays_by_weight[level] / row.plays, 1) if row.plays else None,
            "theoretical": round(100 * row.chance[level] / total_chance, 1) if total_chance else None,
            "per_track": round(row.plays_by_weight[level] / row.by_weight[level], 2) if row.by_weight[level] else None,
        } for level in range(6) if row.by_weight[level] or row.plays_by_weight[level]]}


def _new_music(category_id, per_day, promotion, now) -> dict | None:
    """What new music still needs of this category, against the slots that it may take."""
    rule = promotion.rules.get(category_id)
    if rule is None:
        return {"excluded": True, "short": ""}
    mine = [new for track in promotion.bearers.get(category_id, ()) if (new := promotion.tracks[track]).is_new(now, rule)]
    waiting = sum(not track.spins for track in mine)
    need = 0.0
    for track in mine:
        left = rule.target_days - (now - track.started_at).total_seconds() / 86400
        if left > 0 and track.spins < rule.target_spins:
            need += (rule.target_spins - track.spins) / max(left, 1)
    room = per_day * rule.max_share
    short = ""
    if need > room and mine:
        short = (f"New music cannot all reach its target: it needs about {need:.1f} plays a day, and its share of this category is "
                 f"about {room:.1f}.")
    after = sum(track.spins >= rule.target_spins or track.day(now) >= rule.target_days for track in mine)
    return {"excluded": False, "after": after if promotion.mode == rotation_policy.HYBRID else None, "tracks": len(mine), "waiting": waiting, "need": round(need, 1), "room": round(room, 1), "short": short}
