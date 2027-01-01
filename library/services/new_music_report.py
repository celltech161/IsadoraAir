"""Reports > New Music Performance (docs/ROTATION_WEIGHTS.md): what each new Track was meant to get, what it got, and why not
more. Read only. It counts with new_music.exposure and asks rotation_policy, as the scheduler does: plays come from the play
records, upcoming ones from the approved logs, and copies and parts of one recording share both."""
import csv
import io
from dataclasses import dataclass
from datetime import timedelta

from django.db.models import F
from django.utils import timezone

from library.models import Category, NewMusicTrack, RotationPolicy
from library.services import media_holds, new_music, rotation_policy
from library.services.track_csv_export import spreadsheet_safe

PER_PAGE = 50
#: The most Tracks one report covers, the newest first.
LIMIT = 5000
RANGES = {"30": 30, "90": 90, "365": 365}
STATES = {
    "awaiting_debut": "Awaiting its debut", "behind": "Behind its target", "on_schedule": "On schedule", "achieved": "Target reached",
    "expired": "Window over", "ineligible": "Cannot be promoted",
    "achieved_weighted": "Target reached, weighted preference continues",
    "elapsed_weighted": "Target period over, weighted preference continues",
}
#: In Hybrid a promotion goes on after its target, so these two say which part of it a Track is in.
HYBRID_NAMES = {"behind": "Targeted exposure: behind its target", "on_schedule": "Targeted exposure: on schedule"}
SORTS = {"artist", "title", "category", "added", "approved", "first_play", "spins", "upcoming", "remaining", "weight", "state"}


class Refused(Exception):
    """The reason, for the operator."""


def clean(params) -> dict:
    found = {name: (params.get(name) or "").strip() for name in ("q", "category", "state", "range", "sort")}
    if found["state"] and found["state"] not in STATES or found["range"] and found["range"] not in RANGES \
            or found["category"] and not found["category"].isdecimal() or found["sort"].lstrip("-") not in SORTS | {""}:
        raise Refused("One of the filters has a value that does not exist.")
    found["range"] = found["range"] or "90"
    found["sort"] = found["sort"] or "-approved"
    return found


def _rows(filters, now) -> tuple:
    """Every Track of the report with its state, and the number there would be without the limit."""
    config = RotationPolicy.load_or_default()
    found = NewMusicTrack.objects.filter(track__isnull=False, started_at__gt=now - timedelta(days=RANGES[filters["range"]])
                                         ).exclude(origin=NewMusicTrack.Origin.KNOWN)
    if filters["category"]:
        found = found.filter(track__category_id=filters["category"])
    for term in filters["q"].split("+"):
        if term := term.strip():
            found = found.filter(track__title__icontains=term) | found.filter(track__artist__name__icontains=term)
    total = found.count()
    rows = list(found.order_by("-started_at", "-pk").values(
        "track_id", "entitlement", "origin", "started_at", "ended_at", title_now=F("track__title"),
        artist_now=F("track__artist__name"), category_id=F("track__category_id"), category=F("track__category__name"),
        added=F("track__created_at"), ready=F("track__ready2air"), weight=F("track__rotation_weight"),
        last_played_at=F("track__last_played_at"), blocked=F("track__blocked_slots"))[:LIMIT])
    ids = [row["track_id"] for row in rows]
    state = rotation_policy.promotion_state(config, now)
    shared = {row["entitlement"] for row in rows}
    had = new_music.exposure(new_music.records(min((row["started_at"] for row in rows), default=now) - timedelta(seconds=1),
                                               entitlement__in=shared), now, config.target_days)
    held = set(media_holds.current().filter(track_id__in=ids).values_list("track_id", flat=True))
    belongs = new_music.categories(ids)
    for row in rows:
        exposure = had[row["entitlement"]]
        row["categories"] = [pk for pk in belongs.get(row["track_id"], ()) if pk in state.rules]
        # A Track of several categories has the largest of their targets; each category stops at its own.
        rule = max((state.rules[pk] for pk in row["categories"]), key=lambda rule: rule.target_spins, default=None)
        row["target"] = rule.target_spins if rule else config.target_spins
        row["first_play"], row["spins"], row["plays"] = exposure.first_play, exposure.spins, exposure.plays
        row["debut_due"] = row["started_at"] + timedelta(days=config.debut_days)
        row["target_due"] = row["started_at"] + timedelta(days=min(config.target_days, config.window_days))
        row["upcoming"], row["in_time"] = len(exposure.upcoming), sum(when <= row["target_due"] for when in exposure.upcoming)
        # With Hybrid the promotion ends with the window, otherwise its targets do.
        until = row["started_at"] + timedelta(days=config.window_days) if config.promotion == rotation_policy.HYBRID else row["target_due"]
        row["remaining"] = 0.0 if row["ended_at"] else max(0.0, (until - now).total_seconds() / 86400)
        row["limits"] = _limits(row, rule, row["track_id"] in held)
        new = rotation_policy.Entitlement(exposure.started_at, exposure.ended_at, exposure.spins, exposure.upcoming)
        row["urgency"] = round(new.urgency(rule, now), 2) if rule else 0
        row["state"] = (_hybrid_state if config.promotion == rotation_policy.HYBRID else _state)(row, rule, new, now)
    return rows, total, config, state


def _limits(row, rule, held) -> list:
    """What keeps the Track from being promoted, and then what makes that harder."""
    found = []
    if not row["ready"]:
        found.append("Not Ready to Air")
    if held:
        found.append("On hold in Media Review")
    if rule is None:
        found.append("No category" if row["category_id"] is None else "Its category takes no part in promotion")
    if len(set(row["blocked"] or ())) >= 168:
        found.append("Blocked at every hour")
    row["barred"] = bool(found)
    if row["blocked"] and not len(set(row["blocked"])) >= 168:
        found.append(f"Blocked at {len(set(row['blocked']))} of 168 hours of the week")
    return found


def _state(row, rule, new, now) -> str:
    if row["spins"] >= row["target"]:
        return "achieved"
    if not row["remaining"]:
        return "expired"
    if row["barred"]:
        return "ineligible"
    if not row["spins"]:
        return "awaiting_debut"
    return "behind" if new.urgency(rule, now) > 0 else "on_schedule"


def _hybrid_state(row, rule, new, now) -> str:
    """Where a Track is in Hybrid: first its targets, then the weighted preference until the window ends."""
    if not row["remaining"]:
        return "expired"
    if row["barred"]:
        return "ineligible"
    if row["spins"] >= row["target"]:
        return "achieved_weighted"
    if now >= row["target_due"]:
        return "elapsed_weighted"
    return _state(row, rule, new, now)


def _sorted(rows, sort):
    name = sort.lstrip("-")
    key = {"artist": "artist_now", "title": "title_now", "approved": "started_at"}.get(name, name)

    def value(row):
        found = row[key]
        return list(STATES).index(found) if name == "state" else found.casefold() if isinstance(found, str) else found
    rows.sort(key=lambda row: row["track_id"])
    filled = [row for row in rows if row[key] not in (None, "")]
    last = [row for row in rows if row[key] in (None, "")]
    return sorted(filled, key=value, reverse=sort.startswith("-")) + last              # an empty value comes last either way


def _find(filters, now):
    rows, total, config, state = _rows(filters, now)
    names = dict(Category.objects.values_list("pk", "name"))
    for row in rows:
        _say_where(row, state, names)
    counts = dict.fromkeys(STATES, 0)
    for row in rows:
        counts[row["state"]] += 1
    if filters["state"]:
        rows = [row for row in rows if row["state"] == filters["state"]]
    return _sorted(rows, filters["sort"]), counts, total, config


def _say_where(row, state, names) -> None:
    """In which categories a slot would prefer this Track now: what the scheduler itself answers. And if nowhere, why."""
    pk, barred = row["track_id"], row["barred"]
    row["preferred_in"] = [names[category] for category in row["categories"]
                           if not barred and pk in state.boosted(_Slot(category))]
    row["targeted_in"] = [names[category] for category in row["categories"] if not barred and pk in state.due(_Slot(category))]
    if barred or state.mode == rotation_policy.DISABLED or not row["remaining"]:
        return
    for category in row["categories"]:
        slots, used = state.slots.get(category, (0, 0))
        if pk in state.members.get(category, ()) and pk not in state.bearers.get(category, ()):
            row["limits"].append("A copy or another part of it is promoted in its place; their plays count together")
            break
        if row["state"] != "achieved" and not state.has_room(category):
            days = rotation_policy.SHARE_DAYS
            row["limits"].append(f"New music has its share of {names[category]} for now ({used} of {slots} slots in {days} days)" if used else
                                 f"Too few slots of {names[category]} for the share of new music to make one ({slots} in {days} days)")


@dataclass(frozen=True)
class _Slot:
    """What the policy needs of a category."""
    pk: int


def _factors(row, config) -> dict:
    policy = rotation_policy.SelectionPolicy(**rotation_policy.factors_of(config))
    base, rest, novelty, new = rotation_policy.factors(policy, row["weight"], 0, row["last_played_at"], now=timezone.now(),
                                                       promoted=bool(row["preferred_in"]))
    return {"weight": round(base, 2), "since_played": round(rest, 2), "novelty": round(novelty, 2), "new_music": round(new, 2),
            "product": round(base * rest * novelty * new, 2)}


def states(mode) -> list:
    """``[(state, name)]`` that the report can show in this mode."""
    return [(state, _name(state, mode)) for state in STATES
            if state not in (("achieved",) if mode == rotation_policy.HYBRID else ("achieved_weighted", "elapsed_weighted"))]


def _name(state, mode) -> str:
    return (HYBRID_NAMES if mode == rotation_policy.HYBRID else {}).get(state) or STATES[state]


def page(filters, number, now=None) -> dict:
    now = now or timezone.now()
    rows, counts, total, config = _find(filters, now)
    pages = max(1, -(-len(rows) // PER_PAGE))
    number = min(max(1, number), pages)
    mode, items = config.promotion, []
    for row in rows[(number - 1) * PER_PAGE:number * PER_PAGE]:
        items.append({
            "id": row["track_id"], "artist": row["artist_now"], "title": row["title_now"], "category": row["category"] or "",
            "added": row["added"].isoformat(), "approved": row["started_at"].isoformat(), "origin": row["origin"],
            "first_play": row["first_play"].isoformat() if row["first_play"] else None, "spins": row["spins"],
            "plays": row["plays"], "upcoming": row["upcoming"], "in_time": row["in_time"], "target": row["target"],
            "debut_due": row["debut_due"].isoformat(), "target_due": row["target_due"].isoformat(), "remaining": round(row["remaining"], 1),
            "weight": row["weight"], "state": row["state"], "state_name": _name(row["state"], mode), "limits": row["limits"],
            "preferred_in": row["preferred_in"], "targeted_in": row["targeted_in"],
            "urgency": row["urgency"] if mode in rotation_policy.TARGETING and row["targeted_in"] else None, "factors": _factors(row, config)})
    return {"items": items, "total": len(rows), "page": number, "pages": pages, "counts": counts,
            "left_out": max(0, total - LIMIT), "mode": mode, "mode_name": config.get_promotion_display(),
            "settings": {"window_days": config.window_days, "debut_days": config.debut_days, "target_spins": config.target_spins,
                         "target_days": config.target_days, "max_share": config.max_share}}


HEADER = ("Artist", "Title", "Category", "Date added", "New since", "New by", "First play due by", "First play", "Plays in the target period",
          "All plays since", "Upcoming", "Upcoming within the target period", "Target", "Target due by", "Days left", "Weight", "State",
          "Preferred now in", "Restrictions")


def export(filters, now=None):
    """The lines of the CSV: every Track of the filter."""
    now = now or timezone.now()
    rows, _counts, _total, config = _find(filters, now)
    origins = dict(NewMusicTrack.Origin.choices)

    def when(value):
        return timezone.localtime(value).strftime("%Y-%m-%d %H:%M") if value else ""
    yield "\ufeff"
    for row in [None, *rows]:
        line = io.StringIO()
        csv.writer(line).writerow(HEADER if row is None else [spreadsheet_safe(value) for value in (
            row["artist_now"], row["title_now"], row["category"] or "", when(row["added"]), when(row["started_at"]),
            origins[row["origin"]], when(row["debut_due"]), when(row["first_play"]), row["spins"], row["plays"], row["upcoming"],
            row["in_time"], row["target"], when(row["target_due"]), round(row["remaining"], 1), row["weight"],
            _name(row["state"], config.promotion),
            "; ".join(row["preferred_in"]), "; ".join(row["limits"]))])
        yield line.getvalue()
