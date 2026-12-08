"""Per-rule Library preference for scheduled recordings (decision D3).

A scheduled recording is published exactly like a manual one; only whether it
is offered to the Library may differ. The occurrence that opened the
recording decides: "on" or "off" overrides the station setting captured at
Start, "inherit" keeps it. Manual recordings always keep the station setting.
"""


def register_library(recording):
    from aircheck.manual.protocol import SCHEDULER_PREFIX
    from aircheck.models import RecordingOccurrence

    station = bool(recording.applied.get("register_library"))
    if not recording.authority.startswith(SCHEDULER_PREFIX):
        return station
    preference = recording.applied.get("scheduled_library")
    if preference is None:
        # Roots accepted by the earlier Release B code still carry the owner
        # occurrence in their authenticated authority, even without coverage.
        owner = recording.authority[len(SCHEDULER_PREFIX):]
        preference = RecordingOccurrence.objects.filter(pk=owner).values_list("library", flat=True).first()
    if preference == "on":
        return True
    if preference == "off":
        return False
    return station


# --------------------------------------------------------------------------
# Release D (D4): Library artist/title from the recording's own identity.
#
# Never from the file name (which carries a slug, a time and the recording
# UUID). The identity is what the scheduler and recorder recorded durably:
#
# * Artist -- the program that airs: the first program this file holds, by
#   its stored identity snapshot (the Rotation or Playlist name when the
#   occurrence was created, for generated and custom names alike). A
#   standalone clock window and an operator's manual recording are "Aircheck".
# * Title -- the Program Name (the generated "<program> - YYYY-MM-DD" or the
#   operator's custom name, verbatim) of every program this file holds, the
#   opener first, then in the order they joined (" + "). A manual recording is
#   "Manual Aircheck - YYYY-MM-DD HH:MM" (station-local start).
# * Corrections D4.1: only programs the file itself holds (membership), never
#   every program of its recording root. A file whose programs cannot be
#   established gets a neutral "Aircheck - YYYY-MM-DD HH:MM" title.
# * A continuation leg adds " (part N)" (the first leg is part 1); a
#   recovered leg adds " (recovered)". Both survive truncation of a long title.
# ---------------------------------------------------------------------------
STATION_ARTIST = "Aircheck"
TITLE_LIMIT = 255


def _program_artist(occurrence):
    identity = (occurrence.evidence or {}).get("name") or {}
    if identity.get("program") and occurrence.content_kind:
        return str(identity["program"])            # the snapshot, even if the content was renamed since
    if occurrence.content_kind in ("rotation", "playlist") and occurrence.content_id is not None:
        # Occurrences from before Release D have no stored identity: use the content's name.
        from library.models import Playlist, Rotation

        model = Rotation if occurrence.content_kind == "rotation" else Playlist
        name = model.objects.filter(pk=occurrence.content_id).values_list("name", flat=True).first()
        if name:
            return name
    return STATION_ARTIST


def _local(moment, recording):
    from zoneinfo import ZoneInfo

    from aircheck.scheduling.timeline import station_zone

    try:
        zone = ZoneInfo(recording.applied.get("station_zone") or "")
    except (ValueError, KeyError):
        zone = station_zone()
    return moment.astimezone(zone)


def library_metadata(leg):
    """(artist, title) for a published leg's Library Track."""
    from aircheck.manual.protocol import SCHEDULER_PREFIX
    from aircheck.scheduling.membership import MEMBER, leg_span, memberships

    recording = leg.recording
    artist, names = STATION_ARTIST, []
    if recording.authority.startswith(SCHEDULER_PREFIX):
        members = [m.occurrence for m in memberships(leg) if m.status == MEMBER]
        if members:
            artist = _program_artist(members[0])
        for occurrence in members:
            if occurrence.label not in names:
                names.append(occurrence.label)
        if not names:
            span = leg_span(leg)
            began = span[0] if span else leg.started_at
            names = [f"Aircheck - {_local(began, recording):%Y-%m-%d %H:%M}"]
    if not names:
        names = [f"Manual Aircheck - {_local(recording.requested_at, recording):%Y-%m-%d %H:%M}"]
    suffix = (f" (part {leg.ordinal + 1})" if leg.ordinal else "") + (" (recovered)" if leg.recovered else "")
    title = " + ".join(names)
    if len(title) + len(suffix) > TITLE_LIMIT:
        title = title[:TITLE_LIMIT - len(suffix) - 1].rstrip() + "…"
    return artist[:TITLE_LIMIT], title + suffix
