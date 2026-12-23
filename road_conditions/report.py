"""Event selection, ordering, and deterministic listener-facing text
generation for KanDrive road reports. No generative model anywhere in
this module -- every sentence is built from fixed templates filled in
with verified fields off the normalized RoadEvent (mainly its own
`description`, KDOT's own human-written summary -- see RoadEvent's
docstring on why that field is the principal source) plus a small,
explicitly-listed set of structured fields (route, county, start_time,
detour presence). Nothing here infers a fact the event doesn't already
state.

LENGTH, verified against the real live dataset (14 currently-in-scope
north-central Kansas events at reconnaissance time): the full,
consolidated report runs ~780 words, roughly 5.2-6 minutes of spoken
audio at typical synthesized/radio pacing -- longer than the ~60-180s a
single "traffic and road conditions" segment usually runs. Per the
task's own escalation order, two length-reduction techniques were
applied where they genuinely help without weakening content:

  1. Boilerplate removal (text_normalize.dedupe_similar_sentences):
     KDOT's own description field frequently repeats itself in a
     trailing "Comment: ..." section that substantially restates the
     auto-generated portion above it. Removing that measured
     boilerplate duplication (~930 -> ~780 words across the live
     dataset) is the one length reduction implemented so far, and it
     is lossless -- every fact stated exactly once, none removed.

  2. Grouping by highway and condition, for snow and ice only
     (surface.py). Construction and closure records differ too much
     from one another to gain from it. In a storm, though, KDOT files
     one identically worded record per stretch: the first real one
     (December 22, 2026) had 19 events and ran 7 min 18 s. Every
     stretch and every detail is still spoken.

Splitting into multiple files/tracks (the task's fourth technique) was
already rejected architecturally in the output-unit design (see
PROJECT_NOTES.md / the implementation report) -- RotationSlot's own
"not a guarantee" random-weighted selection means a multi-part report
could play out of logical order.

Net conclusion, reported rather than silently engineered around per
the task's explicit "do not arbitrarily discard high-impact events to
meet a short duration target": ~5-6 minutes is what fourteen genuinely
distinct, currently-active KDOT advisories across a multi-county region
actually amount to once real duplication is removed. This is treated as
an accurate reflection of current road conditions, not a defect. If
future experience shows this is impractical for on-air use, the
sharpest next lever is operator-side (covering fewer counties/routes,
raising RoadConditionsConfiguration.min_priority, or shortening
max_event_age_days/lookahead_days) -- all already-existing, already-
configurable knobs -- rather than a new report-side length cap.
"""
import hashlib
import json
from datetime import timedelta

from django.utils import timezone as dj_timezone

from . import surface
from .models import RoadConditionsConfiguration, RoadEvent
from .synthesis import AUDIO_FORMAT_VERSION
from .text_normalize import normalize_for_speech, normalize_route_notation

# Schema/pipeline version for compute_report_fingerprint()'s own
# payload shape -- separate from synthesis.AUDIO_FORMAT_VERSION (which
# versions the actual audio-encoding pipeline; see that constant's own
# comment). Bump THIS one when what's fingerprinted, or how it's
# interpreted, materially changes (e.g. a new field is added/removed
# from the payload, or an existing field's meaning changes) -- that
# forces every existing "unchanged" report to regenerate on its next
# cycle, deliberately, without needing an actual source/text/voice
# change to trigger it. Never derived from a git commit or timestamp.
# 2: voice-neutral semantic fingerprint (1.24-B) -- announcer, voice slot,
# engine and model no longer take part.
REPORT_FINGERPRINT_VERSION = 2

# Left literally in the semantic script, so a different announcer never
# looks like different report content.
ANNOUNCER_PLACEHOLDER = "{announcer_name}"

# device-status ("automated traffic signals" etc.) is infrastructure/
# administrative status, not something a motorist needs to plan a
# drive around -- excluded from selection entirely, UNLESS the event
# also carries a real is-cause reason underneath (see
# RoadEvent.cause_categories / _effective_category() below) -- a real
# live example has a top-level "automated traffic signals"/
# "device-status" headline but records "lane is closed"/"closure" and
# "bridge construction"/"roadwork" as the actual is-cause reasons, and
# that content must not be silently dropped just because of what KDOT
# chose as the record's own top-level summary. Every other real
# headline_category observed live (closure, roadwork, restriction,
# warning, mobile-situation, special-event) already carries genuine
# motorist-relevant content directly and is eligible as-is.
EXCLUDED_HEADLINE_CATEGORIES = {"device-status"}

# Coarse severity tiers, matching the task's own suggested order
# (1 full closures, 2 serious restrictions/hazards, 3 snow and ice on
# the road, 4 significant construction, 5 routine construction,
# 6 planned future work) --
# "planned" is checked FIRST and always sorts last regardless of
# category, per "distinguish future work from a restriction already in
# effect." Within a tier, RoadEvent.priority (KDOT's own 1-10 signal)
# breaks ties -- deliberately NOT keyword-matching headline_code
# strings, which KDOT can add to at any time (see services.py's
# normalize_event docstring on the same principle).
_TIER_CLOSURE = 0
_TIER_SERIOUS = 1
_TIER_SURFACE = 2
_TIER_SIGNIFICANT_CONSTRUCTION = 3
_TIER_ROUTINE_CONSTRUCTION = 4
_TIER_PLANNED = 5

# Priority (1-10) at or above which an in-effect roadwork/mobile-
# situation/special-event record counts as "significant" rather than
# "routine" -- the midpoint of KDOT's own scale, not an arbitrary
# keyword guess.
_SIGNIFICANT_PRIORITY_THRESHOLD = 5


def feed_freshness(config=None):
    """One of "fresh" / "stale" / "failed" / "disabled" -- the signal
    used to decide whether a report may be rendered at all, and so whether
    "no current events" may ever be spoken as an all-clear (see
    build_no_events_message()). It never changes a published report or its
    Ready-to-Air flag. Never conflates a
    failed/stale fetch with "no road problems" -- see the task's own
    explicit requirement on this point."""
    config = config or RoadConditionsConfiguration.load()
    if not config.enabled:
        return "disabled"
    if config.last_error:
        # last_error is cleared on every success/partial outcome (see
        # services._record_run) -- non-empty means the MOST RECENT
        # attempt is the one that failed, not a stale leftover from
        # some earlier failure that a later success already overwrote.
        return "failed"
    if config.is_stale:
        return "stale"
    return "fresh"


def select_events(now=None):
    """Every currently speakable RoadEvent, ordered by severity tier
    then KDOT's own priority. Filters on source_active=True,
    in_scope=True -- exactly RoadEvent.is_current's own two flags,
    applied at the queryset level for efficiency; equivalent to
    `[e for e in RoadEvent.objects.all() if e.is_current]`. `in_scope`
    already reflects every one of RoadConditionsConfiguration's
    coverage filters (counties/routes/event_classifications/
    min_priority/max_event_age_days/lookahead_days) as of the last
    complete sync -- nothing here re-applies or second-guesses those.

    Excludes device-status/administrative records with no real is-cause
    reason underneath (see _effective_category() -- a device-status
    record that DOES carry a genuine closure/roadwork/etc. cause is
    kept) and any record with a blank description (nothing to speak,
    and normalize_event() guarantees this is rare/anomalous, not the
    normal case -- 231/231 live events carried one at reconnaissance
    time).

    Does not attempt cross-event "same real-world condition, different
    event-id" deduplication -- the schema provides no reliable signal
    to detect that (two different CARS events on the same route near
    each other could be genuinely distinct incidents), and services.py
    already deduplicates literal repeated event-ids within one API
    response. Documented as a known limitation, not silently guessed
    at with a fragile text-similarity heuristic."""
    now = now or dj_timezone.now()
    qs = (
        RoadEvent.objects
        .filter(source_active=True, in_scope=True)
        .exclude(description="")
    )
    # Not filtered at the queryset level (unlike the old plain
    # .exclude(headline_category__in=...)) -- excluding correctly now
    # depends on _effective_category(), which also has to look at
    # cause_categories, not just the indexed headline_category column.
    # Dataset size here is small (low hundreds of rows at reconnaissance
    # time), so a Python-level filter is not a real cost.
    events = [e for e in qs if _effective_category(e) not in EXCLUDED_HEADLINE_CATEGORIES]
    home = {c.lower() for c in RoadConditionsConfiguration.load().counties_set}
    events.sort(key=lambda e: _order(e, now, home))
    return events


def _order(event, now, home):
    """Snow and ice: the station's own counties first, then the worst. KDOT numbers these the other way round from
    construction: on December 22, 2026 icy bridges were 2, completely covered 3, partially covered 4, wet with icy
    spots 6."""
    tier = _severity_tier(event, now)
    if tier == _TIER_SURFACE:
        away = not home & {str(c).lower() for c in event.counties or ()}
        return tier, away, event.priority if event.priority is not None else 99, event.external_id
    return tier, False, -(event.priority or 0), event.external_id


def _effective_category(event):
    """The category to use for BOTH inclusion (select_events()) and
    severity-tiering (_severity_tier()) decisions. Normally just the
    event's own top-level headline_category -- but for an event whose
    headline_category is itself excluded (see EXCLUDED_HEADLINE_
    CATEGORIES) AND that carries a real is-cause reason underneath
    (RoadEvent.cause_categories -- see services.extract_cause_
    categories()), the most severe of those real causes is used
    instead. This is what lets a record whose top-level headline is
    "automated traffic signals"/"device-status" but whose actual
    is-cause reason is "lane is closed"/"closure" both (a) survive
    select_events()'s exclusion and (b) sort into the CLOSURE tier it
    actually deserves, rather than either being dropped entirely or
    accidentally landing in the routine-construction fallback tier
    _severity_tier() used to give any unrecognized category.

    When cause_categories has more than one real cause, the most
    severe wins (same tier ordering _severity_tier() itself uses) --
    an event that's both a closure and roadwork cause is a closure
    first. An is-cause category this module doesn't otherwise
    recognize falls back to a stable, deterministic (sorted) choice
    rather than being silently dropped from consideration."""
    if event.headline_category not in EXCLUDED_HEADLINE_CATEGORIES:
        return event.headline_category
    causes = set(event.cause_categories or []) - EXCLUDED_HEADLINE_CATEGORIES
    if not causes:
        return event.headline_category  # no real cause found -- stays excluded, unchanged
    for candidate in ("closure", "warning", "restriction", "roadwork", "mobile-situation", "special-event"):
        if candidate in causes:
            return candidate
    return sorted(causes)[0]  # an is-cause category we don't otherwise recognize


def _is_planned(event, now):
    return event.start_time is not None and event.start_time > now


def _severity_tier(event, now):
    if _is_planned(event, now):
        return _TIER_PLANNED
    category = _effective_category(event)
    if category == "closure":
        return _TIER_CLOSURE
    if category in ("warning", "restriction"):
        return _TIER_SERIOUS
    if category in surface.CATEGORIES:
        return _TIER_SURFACE
    if category in ("roadwork", "mobile-situation", "special-event"):
        priority = event.priority if event.priority is not None else _SIGNIFICANT_PRIORITY_THRESHOLD
        return _TIER_SIGNIFICANT_CONSTRUCTION if priority >= _SIGNIFICANT_PRIORITY_THRESHOLD else _TIER_ROUTINE_CONSTRUCTION
    # An unrecognized future headline_category -- KDOT can introduce
    # one at any time. Land it in the routine bucket (spoken, not
    # silently dropped) rather than guessing a severity it hasn't earned.
    return _TIER_ROUTINE_CONSTRUCTION


def has_detour(event):
    """True if the source payload documents a detour anywhere in
    details[].descriptions[] -- PRESENCE only. Never narrates the
    detour's own turn-by-turn locations-on-detour list (a real live
    event carried 1,872 waypoints there -- see RoadEvent's raw_payload
    docstring) -- the task explicitly wants a detour mentioned without
    reading a long coordinate list, and "a detour exists" is the one
    fact from that structure safe to state on air."""
    details = event.raw_payload.get("details") if isinstance(event.raw_payload, dict) else None
    if not isinstance(details, list):
        return False
    for detail in details:
        if not isinstance(detail, dict):
            continue
        descriptions = detail.get("descriptions")
        if not isinstance(descriptions, list):
            continue
        for desc in descriptions:
            if isinstance(desc, dict) and desc.get("description-type") == "DetourDescription":
                return True
    return False


def _format_routes(event):
    routes = event.routes or ([event.primary_route] if event.primary_route else [])
    routes = [normalize_route_notation(r) for r in routes if r]
    if not routes:
        return ""
    if len(routes) == 1:
        return routes[0]
    return " and ".join(routes)


def _format_counties(counties):
    """Plain "X, Y, and Z counties" -- deliberately does NOT claim
    "county line"/"boundary" even when 3+ counties are listed (a real
    style example in the task phrases it that way, but that's the
    event's own boundary framing where it happens to be one -- this
    project has no reliable signal that a given multi-county event IS
    a shared boundary point rather than a long route simply passing
    through several counties, so it states only the verified fact:
    which counties are involved)."""
    counties = [c for c in (counties or []) if c]
    if not counties:
        return ""
    if len(counties) == 1:
        return f"{counties[0]} County"
    if len(counties) == 2:
        return f"{counties[0]} and {counties[1]} counties"
    return f"{', '.join(counties[:-1])}, and {counties[-1]} counties"


def _planned_prefix(event, now):
    if not _is_planned(event, now):
        return ""
    local_start = dj_timezone.localtime(event.start_time)
    return f"Beginning {local_start.strftime('%B %-d')}, this is planned work: "


def build_event_script(event, now=None):
    """One event's complete spoken sentence(s). See the module
    docstring for the sourcing rule: structured fields (route, county,
    start_time, detour presence) for the lead-in and framing only;
    event.description (normalized for speech) carries the actual
    condition/boundary/impact/timing content, verbatim as KDOT wrote
    it -- never independently re-narrated, which would risk
    contradicting or duplicating it."""
    now = now or dj_timezone.now()
    normalized_description = normalize_for_speech(event.description)
    route_display = _format_routes(event)
    county_display = _format_counties(event.counties)
    if route_display and normalized_description.startswith(f"{route_display}: "):
        normalized_description = normalized_description[len(route_display) + 2:]      # the lead-in names it already
    if normalized_description and normalized_description[-1] not in ".!?":
        normalized_description += "."                      # or it runs into the next item

    lead_bits = []
    if route_display:
        lead_bits.append(f"On {route_display}")
    if county_display:
        lead_bits.append(f"in {county_display}")
    lead = ", ".join(lead_bits)

    sentence = _planned_prefix(event, now)
    if lead:
        sentence += f"{lead}, KDOT reports: {normalized_description}"
    else:
        sentence += f"KDOT reports: {normalized_description}"

    if has_detour(event):
        sentence += " Motorists should use the posted detour."

    return sentence


class ReportBuildError(Exception):
    """Raised when an individual event's script cannot be safely built.
    The whole generation cycle is treated as failed rather than silently
    dropping that one event (which could leave a closure or restriction
    missing with nothing to indicate why) or airing malformed text --
    see the task's own "individual event formatting failures... must
    not silently produce misleading audio" requirement. The message
    always names the offending event's external_id so the failure is
    reportable and actionable, not a bare traceback."""


def build_event_scripts(events, now=None):
    """Every item's script, in the already-sorted order. An item is one
    event, except that snow and ice records of the same highway and
    condition share one, at the first one's place (surface.py). The same
    pieces build_full_report() joins into one string, exposed
    separately for callers that need the individual audio-segment
    boundaries (e.g. inserting a transition sound effect between items --
    see synthesis.py's synthesize_road_report() `segments` argument and
    compose_report_segments() below). Kept as the single place this
    per-event loop and its error isolation live, so build_full_report()
    and any segment-aware caller can never drift on what "one event's
    script" means or how a per-event failure is reported.

    Raises ReportBuildError (naming the specific event) rather than
    letting a per-event formatting bug propagate as a bare, unattributed
    exception -- every event is built inside its own try/except so a
    failure is always traceable to the one event that caused it, even
    though the practical effect (this generation cycle produces nothing)
    is the same as any other complete failure."""
    now = now or dj_timezone.now()
    scripts, groups = [], {}
    for event in events:
        try:
            stretch = surface.parse(event) if not has_detour(event) else None
            if stretch is None:
                scripts.append(build_event_script(event, now))
                continue
            key = (stretch.route, stretch.condition, stretch.is_roadway)
            if key not in groups:
                groups[key] = (len(scripts), [])
                scripts.append(None)
            place, stretches = groups[key]
            stretches.append(stretch)
            scripts[place] = surface.build_script(stretches, _format_counties)
        except Exception as exc:
            raise ReportBuildError(
                f"Failed to build script for event {event.external_id!r}: {exc!r}"
            ) from exc
    return scripts


def build_full_report(events, now=None):
    """Concatenates every event's script, in the already-sorted order.
    Returns "" for an empty list -- callers decide separately whether a
    no-advisory message may be spoken (see build_no_events_message() /
    feed_freshness()).

    Raises ReportBuildError (naming the specific event) -- see
    build_event_scripts(), which this is a thin wrapper around."""
    return " ".join(build_event_scripts(events, now))


def build_no_events_message():
    """Only ever appropriate when feed_freshness() == "fresh" AND
    select_events() is empty -- callers are responsible for that
    check; this function itself doesn't re-verify freshness, so it
    must never be called from a stale/failed/disabled state."""
    return (
        "As of the latest KanDrive update, KDOT is not reporting any "
        "significant road conditions for the north-central Kansas area."
    )


def compose_report_script(body, config, announcer_name=""):
    """Assembles the final on-air script: [preamble] + [body] + [postamble].

    Station framing is kept entirely separate from event/body generation
    on purpose -- build_event_script()/build_full_report()/
    build_no_events_message() know nothing about Oak Grove Radio's own
    on-air branding, and this function knows nothing about KDOT events;
    it only assembles already-built text. `body` is normally the return
    value of build_full_report() or build_no_events_message(), but this
    function doesn't care which -- either way it's just "the middle."

    `{announcer_name}` is the one supported substitution token, applied
    to BOTH config.report_preamble and config.report_postamble (not just
    the postamble) so an operator can freely use it in either admin
    field -- the config help text doesn't restrict it to one field, and
    there's no reason it should be silently unsupported in the other.
    Deliberately a plain, explicit str.replace() rather than Python's
    own str.format(): admin-entered text must never be treated as a
    format string, so an unrelated/unmatched literal '{' or '}' a
    station manager types or pastes into either field can never raise a
    KeyError/IndexError or otherwise misbehave -- it just passes through
    unchanged, exactly like any other character.

    A blank preamble or postamble (after stripping whitespace) simply
    omits that piece -- only the genuinely nonblank pieces are joined,
    with a single space between them, so two blank fields plus a body
    produce just the body, with no stray leading/trailing whitespace or
    doubled-up spacing."""
    preamble, postamble = _resolve_framing(config, announcer_name)
    pieces = [piece for piece in (preamble, body, postamble) if piece]
    return " ".join(pieces)


def _resolve_framing(config, announcer_name):
    """Trim + {announcer_name}-substitute config.report_preamble/
    report_postamble -- the one piece of logic compose_report_script()
    (single combined string) and compose_report_segments() (per-item
    audio-segment list, below) share, so the two can never define
    "blank" or handle {announcer_name} differently. See
    compose_report_script()'s own docstring for why this is a plain
    str.replace() rather than str.format()."""
    preamble = (config.report_preamble or "").strip().replace("{announcer_name}", announcer_name)
    postamble = (config.report_postamble or "").strip().replace("{announcer_name}", announcer_name)
    return preamble, postamble


def compose_report_segments(body_pieces, config, announcer_name=""):
    """Like compose_report_script(), but for a caller that needs the
    report as a LIST of separately-synthesizable segments instead of
    one joined string -- specifically, synthesize_road_report()'s
    transition-sound path (see synthesis.py), which needs a real
    audio-level boundary between each road-condition item to insert a
    sound effect at. `body_pieces` is normally build_event_scripts()'s
    own return value (one piece per item).

    The preamble is folded into the FIRST piece and the postamble into
    the LAST -- never their own separate pieces -- so a transition
    sound is only ever inserted strictly BETWEEN two items, never
    between the preamble and the first item or between the last item
    and the postamble (matching the KNS show ingest script's own
    woosh-between-stories convention: never immediately next to the
    bumper either). Concatenating the returned list with a single
    space joiner reproduces compose_report_script()'s own output
    exactly, given the same body joined with spaces as `body` there --
    the two share `_resolve_framing()` specifically so this equivalence
    can't drift.

    Blank pieces in `body_pieces` are dropped entirely (nothing to
    synthesize). If every piece is blank, returns a single-element list
    containing just the nonblank preamble/postamble (space-joined), or
    an empty list if those are blank too -- callers should treat a
    length-0 or length-1 result as "no meaningful segment boundary",
    i.e. no transition sound is possible."""
    preamble, postamble = _resolve_framing(config, announcer_name)
    segments = [piece for piece in body_pieces if piece]
    if preamble:
        segments = [f"{preamble} {segments[0]}", *segments[1:]] if segments else [preamble]
    if postamble:
        segments = [*segments[:-1], f"{segments[-1]} {postamble}"] if segments else [postamble]
    return segments


def compose_semantic_script(body, config):
    """The voice-neutral script compute_report_fingerprint() identifies:
    compose_report_script() with the {announcer_name} token left as it is."""
    return compose_report_script(body, config, announcer_name=ANNOUNCER_PLACEHOLDER)


def compute_report_fingerprint(semantic_text, transition_active,
                               transition_sound_fingerprint=None, segment_count=None):
    """SHA-256 hex digest of what the report SAYS and how it is assembled
    -- the one identity that decides whether routine audio must be
    rendered again (stored in RoadConditionsConfiguration.
    last_report_fingerprint and in the published audio's provenance).

    Deliberately voice-neutral: the announcer's name, the voice schedule
    slot, the TTS engine, the provider voice and the model take no part.
    An announcer shift, a persona rename, a voice remap or a model change
    alone must not re-render an unchanged report; it stays in the voice
    that rendered it until the content changes. What actually rendered
    the audio is recorded separately (synthesis.py's provenance).

    Deliberately fingerprints the final composed script, never
    RoadEvent.payload_checksum or a raw KDOT response: preamble/postamble
    edits, template changes, event order (severity) and an event's own
    wording changing because wall-clock time crossed its start_time
    (planned -> in effect -- see _planned_prefix()) all change what is
    spoken. KDOT's own record timestamps never reach the script.

    `semantic_text` must come from compose_semantic_script(). Runs of
    whitespace are collapsed, so formatting alone changes nothing.

    `transition_active`/`transition_sound_fingerprint`/`segment_count`
    must reflect what this run would ACTUALLY do, not merely the
    config's enabled/path settings: an unusable transition sound is
    passed as transition_active=False, matching the plain-synthesis
    fallback. The sound is identified by content hash (synthesis.
    hash_file_sha256()), not pathname. `segment_count` is ignored when
    the transition is inactive.

    `version` (REPORT_FINGERPRINT_VERSION) and `audio_format_version`
    (synthesis.AUDIO_FORMAT_VERSION) can be bumped to force one
    deliberate re-render.

    Canonical serialization: sort_keys=True, compact separators, UTF-8."""
    payload = {
        "version": REPORT_FINGERPRINT_VERSION,
        "text": " ".join(semantic_text.split()),
        "transition": {
            "active": bool(transition_active),
            "sound_fingerprint": transition_sound_fingerprint if transition_active else None,
            "segment_count": segment_count if transition_active else None,
        },
        "audio_format_version": AUDIO_FORMAT_VERSION,
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
