"""Reports > New Music Performance (docs/ROTATION_WEIGHTS.md): what each new Track was meant to get, what it got, and why not
more. Read only. Plays come from the play records and upcoming ones from the approved logs; nothing is counted twice or kept."""
import csv
import io
from datetime import timedelta

from django.db.models import Count, F, Min, Q
from django.utils import timezone

from library.models import LogItem, NewMusicTrack, PlayEvent, RotationPolicy
from library.services import media_holds, rotation_policy
from library.services.track_csv_export import spreadsheet_safe

PER_PAGE = 50
#: The most Tracks one report covers, the newest first.
LIMIT = 5000
RANGES = {"30": 30, "90": 90, "365": 365}
STATES = {
    "awaiting_debut": "Awaiting its debut", "behind": "Behind its target", "on_schedule": "On schedule", "achieved": "Target reached",
    "expired": "Window over", "ineligible": "Cannot be promoted",
}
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
    rules = rotation_policy.rules(config)
    records = NewMusicTrack.objects.filter(track__isnull=False, started_at__gt=now - timedelta(days=RANGES[filters["range"]])
                                           ).exclude(origin=NewMusicTrack.Origin.KNOWN)
    if filters["category"]:
        records = records.filter(track__category_id=filters["category"])
    for term in filters["q"].split("+"):
        if term := term.strip():
            records = records.filter(track__title__icontains=term) | records.filter(track__artist__name__icontains=term)
    total = records.count()
    rows = list(records.order_by("-started_at", "-pk").values(
        "track_id", "origin", "started_at", "ended_at", "earlier_spins", title_now=F("track__title"),
        artist_now=F("track__artist__name"), category_id=F("track__category_id"), category=F("track__category__name"),
        added=F("track__created_at"), ready=F("track__ready2air"), weight=F("track__rotation_weight"),
        last_played_at=F("track__last_played_at"), blocked=F("track__blocked_slots"))[:LIMIT])
    ids = [row["track_id"] for row in rows]
    state = rotation_policy.promotion_state(config, now)
    aired = {pk: (first, within, all_) for pk, first, within, all_ in _plays(ids, config.target_days)}
    held = set(media_holds.current().filter(track_id__in=ids).values_list("track_id", flat=True))
    upcoming = _upcoming(ids, now)
    for row in rows:
        rule = rules.get(row["category_id"])
        first, within, every = aired.get(row["track_id"], (None, 0, 0))
        row["first_play"], row["spins"], row["plays"] = first, within + row["earlier_spins"], every + row["earlier_spins"]
        row["upcoming"] = upcoming.get(row["track_id"], 0)
        row["target"] = (rule or rotation_policy.Rule(target_spins=config.target_spins)).target_spins
        ends = row["started_at"] + timedelta(days=min(config.target_days, config.window_days))
        row["remaining"] = 0.0 if row["ended_at"] else max(0.0, (ends - now).total_seconds() / 86400)
        row["limits"] = _limits(row, rule, row["track_id"] in held)
        row["state"] = _state(row, rule, config, now)
        new = state.tracks.get(row["track_id"])
        row["urgency"] = round(new.urgency(now), 2) if new and row["state"] in ("awaiting_debut", "behind") else 0
    return rows, total, config


def _plays(ids, target_days):
    began = F("track__new_music__started_at")
    return (PlayEvent.objects.filter(track_id__in=ids, started_at__gte=began).order_by().values_list("track_id").annotate(
        first=Min("started_at"), within=Count("pk", filter=Q(started_at__lte=began + timedelta(days=target_days))), n=Count("pk")))


def _upcoming(ids, now) -> dict:
    return dict(LogItem.objects.filter(track_id__in=ids, playlist_log__status="approved", played_at__isnull=True,
                                       scheduled_time__gte=now).order_by().values_list("track_id").annotate(n=Count("pk")))


def _limits(row, rule, held) -> list:
    """What keeps the Track from being promoted, and then what makes that harder."""
    found = []
    if not row["ready"]:
        found.append("Not Ready to Air")
    if held:
        found.append("On hold in Media Review")
    if row["category_id"] is None:
        found.append("No category")
    elif rule is None:
        found.append("Its category takes no part in promotion")
    if len(set(row["blocked"] or ())) >= 168:
        found.append("Blocked at every hour")
    row["barred"] = bool(found)
    if row["blocked"] and not len(set(row["blocked"])) >= 168:
        found.append(f"Blocked at {len(set(row['blocked']))} of 168 hours of the week")
    return found


def _state(row, rule, config, now) -> str:
    if row["spins"] >= row["target"]:
        return "achieved"
    if not row["remaining"]:
        return "expired"
    if row["barred"]:
        return "ineligible"
    if not row["spins"]:
        return "awaiting_debut"
    new = rotation_policy.NewTrack(row["started_at"], row["category_id"], rule, row["spins"], row["upcoming"])
    return "behind" if new.urgency(now) > 0 else "on_schedule"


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
    rows, total, config = _rows(filters, now)
    counts = dict.fromkeys(STATES, 0)
    for row in rows:
        counts[row["state"]] += 1
    if filters["state"]:
        rows = [row for row in rows if row["state"] == filters["state"]]
    return _sorted(rows, filters["sort"]), counts, total, config


def _factors(row, config, promoting) -> dict:
    policy = rotation_policy.SelectionPolicy(config.multipliers, config.never_played_factor, config.dormant_factor,
                                             config.new_music_factor)
    base, rest, novelty, new = rotation_policy.factors(policy, row["weight"], 0, row["last_played_at"], now=timezone.now(),
                                                       promoted=promoting)
    return {"weight": round(base, 2), "since_played": round(rest, 2), "novelty": round(novelty, 2), "new_music": round(new, 2),
            "product": round(base * rest * novelty * new, 2)}


def page(filters, number, now=None) -> dict:
    now = now or timezone.now()
    rows, counts, total, config = _find(filters, now)
    pages = max(1, -(-len(rows) // PER_PAGE))
    number = min(max(1, number), pages)
    shown = rows[(number - 1) * PER_PAGE:number * PER_PAGE]
    state = rotation_policy.promotion_state(config, now)
    mode = config.promotion
    items = []
    for row in shown:
        active = row["state"] in ("awaiting_debut", "behind") if mode == rotation_policy.TARGETED else row["track_id"] in state.tracks
        rule, promoting = state.rules.get(row["category_id"]), mode != rotation_policy.DISABLED and active and not row["barred"]
        limits = list(row["limits"])
        if promoting and rule:
            slots, used = state.slots.get(row["category_id"], (0, 0))
            if used + 1 > rule.max_share * (slots + 1):
                limits.append(f"New music has its share of the category for now ({used} of {slots} slots in 7 days)")
                promoting = False
        items.append({
            "id": row["track_id"], "artist": row["artist_now"], "title": row["title_now"], "category": row["category"] or "",
            "added": row["added"].isoformat(), "approved": row["started_at"].isoformat(), "origin": row["origin"],
            "first_play": row["first_play"].isoformat() if row["first_play"] else None, "spins": row["spins"],
            "plays": row["plays"], "upcoming": row["upcoming"], "target": row["target"], "remaining": round(row["remaining"], 1),
            "weight": row["weight"], "state": row["state"], "state_name": STATES[row["state"]], "limits": limits,
            "urgency": row["urgency"] if mode == rotation_policy.TARGETED else None, "factors": _factors(row, config, promoting)})
    return {"items": items, "total": len(rows), "page": number, "pages": pages, "counts": counts,
            "left_out": max(0, total - LIMIT), "mode": mode, "mode_name": config.get_promotion_display(),
            "settings": {"window_days": config.window_days, "debut_days": config.debut_days, "target_spins": config.target_spins,
                         "target_days": config.target_days, "max_share": config.max_share}}


HEADER = ("Artist", "Title", "Category", "Date added", "New since", "New by", "First play", "Plays in the target period", "All plays since",
          "Upcoming", "Target", "Days left", "Weight", "State", "Restrictions")


def export(filters, now=None):
    """The lines of the CSV: every Track of the filter."""
    now = now or timezone.now()
    rows, _counts, _total, _config = _find(filters, now)
    origins = dict(NewMusicTrack.Origin.choices)

    def when(value):
        return timezone.localtime(value).strftime("%Y-%m-%d %H:%M") if value else ""
    yield "\ufeff"
    for row in [None, *rows]:
        line = io.StringIO()
        csv.writer(line).writerow(HEADER if row is None else [spreadsheet_safe(value) for value in (
            row["artist_now"], row["title_now"], row["category"] or "", when(row["added"]), when(row["started_at"]),
            origins[row["origin"]], when(row["first_play"]), row["spins"], row["plays"], row["upcoming"], row["target"],
            round(row["remaining"], 1), row["weight"], STATES[row["state"]], "; ".join(row["limits"]))])
        yield line.getvalue()

