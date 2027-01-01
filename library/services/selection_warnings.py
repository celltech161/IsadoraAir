"""How Monitoring shows the event "Hour log selection needs attention" (log_builder writes it).

Everything that is said comes from the event itself, as it was when the hour was built. Only the links lead to what is there now."""
from datetime import date
from urllib.parse import urlencode

from django.urls import reverse

from library.services.log_builder import ATTENTION_TITLE, landing_text

SEPARATION = {"shorter": "shorter separation times", "none": "no artist or title separation", "repeat": "a repeat within the hour"}


def describe(title, detail, reachable) -> dict | None:
    """``{"headline", "lines", "links"}`` for such an event, also of an earlier release; None for any other. ``reachable(path)``: whether
    the reader may open a page."""
    if title != ATTENTION_TITLE or not isinstance(detail, dict):
        return None
    try:
        return _describe(detail, reachable)
    except (TypeError, ValueError, KeyError, AttributeError):
        return None                                  # an unexpected shape is shown as it is


def _describe(detail, reachable):
    day, hour = date.fromisoformat(detail["date"]), int(detail["hour"])
    unfilled, empty = detail.get("unfilled_slots") or [], detail.get("pool_exhausted_picks") or 0
    landings = detail.get("landings") or []
    missed = [landing for landing in landings if abs(landing["error_seconds"]) > landing["tolerance_seconds"]]
    told = ([f"{empty} slot{'s' * (empty != 1)} left empty"] if empty else []) + (
        [f"landing missed by {max(abs(landing['error_seconds']) for landing in missed):.0f} s"] if missed else
        [f"landing missed by {max(detail['landing_errors']):.0f} s"] if not landings and not empty and detail.get("landing_errors") else [])
    lines = []
    for slot in unfilled:
        if "segment_start" not in slot:
            continue
        place = f"{slot['source'].capitalize()} '{slot['source_name']}', slot {slot['slot']} of {slot['slots']}, due at {slot['at']}"
        lines.append(f"{place}: {slot['category'] or 'no category'} left empty. {_sentence(slot['reason'])}")
        if slot.get("holidays"):
            lines[-1] += f" A holiday Track ({', '.join(slot['holidays'])}) was looked for first."
    if lines and empty > len(lines):
        lines.append(f"And {empty - len(lines)} more.")
    lines += [_sentence(landing_text(landing)) for landing in missed]
    lines = lines or [_sentence(reason) for reason in detail.get("reasons") or ()]
    for slot in detail.get("held_slots") or ():
        lines.append(f"Slot {slot['slot']} at {slot['at']}: '{slot['title']}' is on hold and was left out.")
    if relaxed := detail.get("relaxed_picks"):
        kinds = sorted({SEPARATION.get(slot["how"], slot["how"]) for slot in detail.get("relaxed_slots") or ()})
        lines.append(f"{relaxed} other pick{'s' * (relaxed != 1)} needed {', '.join(kinds)}. That is usual for small categories.")
    if profile := detail.get("schedule_profile"):
        lines.append(f"Schedule profile: {profile['name']}.")
    links = [("Hour log", f"{reverse('library:logs')}?{urlencode({'date': day.isoformat(), 'hour': hour})}")]
    links += [(f"Rotation {name}", f"{reverse('library:rotations')}?{urlencode({'rotation': pk})}") for pk, name in sorted({
        (slot["source_id"], slot["source_name"]) for slot in [*unfilled, *missed] if slot.get("source") == "rotation"})]
    if unfilled:
        links.append(("Category Health", reverse("library:category-health")))
    return {"headline": f"{day:%a %b} {day.day}, {hour:02d}:00: {', '.join(told) or 'see the details'}", "lines": lines,
            "links": [{"label": label, "url": url} for label, url in links if reachable(url.partition("?")[0])]}


def _sentence(text):
    return f"{text[:1].upper()}{text[1:]}."
