"""Road-surface conditions (snow, ice) for the spoken KanDrive report: one item per highway and condition.

In a storm KanDrive files one record per stretch of highway, all worded alike. Read one by one, the first real storm
(December 22, 2026: 19 records) took over seven minutes. This module reads KDOT's own fixed form,

    US 81: Roadway is completely covered with snow. Between A (place) and B (place). <repeat>. <details>.

and says the highway and the condition once, then each stretch with its own details. Every stretch and every detail is
kept, and a detail is never said of a stretch that KDOT did not report it for. ``parse`` accepts nothing but that form:
any other record keeps its own full wording (report.build_event_script)."""
import re
from dataclasses import dataclass

from .text_normalize import normalize_route_notation, normalize_time_and_misc

#: Headline categories of records that describe the state of the road rather than work or a restriction.
CATEGORIES = {"pavement-condition", "cdot-road-conditions", "visibility-air-quality"}

_FORM = re.compile(r"(?P<route>[^:.]+): (?P<condition>[^.]+)\. Between (?P<ends>[^.]+)\.(?P<rest>.*)", re.DOTALL)
_PLACE = re.compile(r"(?P<at>[^()]+?)(?: \((?P<where>[^()]+)\))?")
_ROADWAY = re.compile(r"(?:the )?roadway is (.+)", re.IGNORECASE)

# KDOT's fixed phrases, as (adjective, noun). Any other sentence is read as it stands.
_DETAILS = {
    "the road is wet": ("wet", None),
    "the road is slippery": ("slippery", None),
    "expect blowing snow": (None, "blowing snow"),
    "expect plowed snow on the roadway": (None, "plowed snow on the roadway"),
    "visibility is reduced": (None, "reduced visibility"),
    "look out for icy bridges": (None, "icy bridges"),
    "the pavement has been treated": (None, "treated pavement"),
}


@dataclass(frozen=True)
class Stretch:
    route: str
    condition: str          # "completely covered with snow", "icy spots"
    is_roadway: bool        # "the roadway is ..." rather than "there are ..."
    start: str
    end: str
    details: tuple          # KDOT's remaining sentences, in its order
    counties: tuple
    position: float         # along the highway, for the order of the stretches


def parse(event) -> Stretch | None:
    """The record as a stretch of road, or None if it is anything but the fixed form."""
    routes = event.routes or ([event.primary_route] if event.primary_route else [])
    if (event.headline_category not in CATEGORIES or len(routes) != 1 or event.start_time is not None
            or event.primary_direction not in ("", "NOT_DIRECTIONAL")):
        return None
    match = _FORM.fullmatch(" ".join(event.description.split()))
    if not match or match["route"] != routes[0]:
        return None
    ends = _ends(match["ends"])
    if ends is None:
        return None
    headline = match["condition"]
    roadway = _ROADWAY.fullmatch(headline)
    if not roadway and headline.lower() != "icy spots":
        return None
    sentences = [s.strip() for s in re.split(r"\.(?:\s+|$)", match["rest"]) if s.strip()]
    if any(s.lower().startswith(("comment:", "more info:", "next update")) for s in sentences):
        return None
    same = {headline.lower(), f"the {headline}".lower()}
    return Stretch(
        route=routes[0], condition=(roadway[1] if roadway else headline).lower(), is_roadway=bool(roadway),
        start=ends[0], end=ends[1], details=tuple(dict.fromkeys(s for s in sentences if s.lower() not in same)),
        counties=tuple(event.counties or ()), position=_position(event))


def _ends(text):
    """"A (place) and B (place)" as two spoken places. None unless exactly one "and" stands outside the brackets."""
    parts = re.split(r" and (?![^()]*\))", text)
    places = [_PLACE.fullmatch(part) for part in parts]
    if len(parts) != 2 or not all(places):
        return None
    return [_place(place["at"], place["where"]) for place in places]


def _place(at, where):
    at = normalize_time_and_misc(normalize_route_notation(at))
    if not where:
        return at
    where = re.sub(r"\bthe (.+) area$", r"\1", normalize_time_and_misc(normalize_route_notation(where)))
    return f"{at} {where}" if where.startswith("near ") else f"{at}, {where}," if where[0].isdigit() else f"{at} at {where}"


def _position(event) -> float:
    try:
        return float(event.raw_payload["details"][0]["locations"][0]["primary-location"]["linear-reference"])
    except (KeyError, IndexError, TypeError, ValueError):
        return 0.0


def _series(items):
    items = list(items)
    return " and ".join(items) if len(items) < 3 else f"{', '.join(items[:-1])}, and {items[-1]}"


def _split(details):
    """(adjectives, nouns, other sentences)"""
    known = [_DETAILS.get(d.lower()) for d in details]
    return ([k[0] for k in known if k and k[0]], [k[1] for k in known if k and k[1]],
            [normalize_time_and_misc(normalize_route_notation(d)) for d, k in zip(details, known) if not k])


def _span(stretch, previous):
    """Where a stretch begins at the end of the one just read, that place is not read again."""
    going_on = previous is not None and stretch.start == previous.end
    return (f"then on to {stretch.end}" if going_on else f"from {stretch.start} to {stretch.end}").rstrip(",")


def build_script(stretches, format_counties) -> str:
    """One item for stretches of the same route and condition."""
    stretches = sorted(stretches, key=lambda s: s.position)
    first = stretches[0]
    counties = format_counties(list(dict.fromkeys(c for s in stretches for c in s.counties)))
    shared = [d for d in first.details if all(d in s.details for s in stretches)]
    text = f"On {normalize_route_notation(first.route)}" + (f", in {counties}" if counties else "")
    text += f", the roadway is {first.condition}" if first.is_roadway else f", there are {first.condition}"
    spans, sentences = [], []
    for previous, stretch in zip([None, *stretches], stretches):
        adjectives, nouns, other = _split([d for d in stretch.details if d not in shared])
        span = _span(stretch, previous)
        if adjectives:
            span += f", {_series(adjectives)}"
        if nouns:
            span += f", with {_series(nouns)}"
        # A sentence we have no short form for must still say which stretch it belongs to.
        spans.append(span + "".join(f", where KDOT says: {o}" for o in other))
    text += (" " if len(spans) == 1 else ": ") + "; ".join(spans) + "."
    adjectives, nouns, other = _split(shared)
    everywhere = " throughout" if len(stretches) > 1 else ""
    if adjectives:
        sentences.append(f"The road is {_series(adjectives)}{everywhere}" + (f", with {_series(nouns)}." if nouns else "."))
    elif nouns:
        sentences.append(f"Expect {_series(nouns)}{everywhere}.")
    sentences += [f"{o}." for o in other]
    return " ".join([text, *sentences])
