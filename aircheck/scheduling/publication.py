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
# * Artist -- the program that airs: the opening occurrence's Rotation or
#   Playlist name. A standalone clock window and an operator's manual
#   recording are "Aircheck".
# * Title -- the opening occurrence's Program Name (the generated
#   "<program> - YYYY-MM-DD" or the operator's custom name, verbatim), then
#   every other occurrence the same recording carried, in the order it joined
#   (" + "). A manual recording is "Manual Aircheck - YYYY-MM-DD HH:MM"
#   (station-local start).
# * A continuation leg adds " (part N)" (the first leg is part 1); a
#   recovered leg adds " (recovered)".
# ---------------------------------------------------------------------------
STATION_ARTIST = "Aircheck"
TITLE_LIMIT = 255


def _program_artist(occurrence):
    from aircheck.scheduling.resolve import naming_identity

    program, _ = naming_identity(occurrence)
    if program and occurrence.content_kind:
        return program
    if occurrence.content_kind in ("rotation", "playlist") and occurrence.content_id is not None:
        # Occurrences from before Release D have no stored identity: use the content's name.
        from library.models import Playlist, Rotation

        model = Rotation if occurrence.content_kind == "rotation" else Playlist
        name = model.objects.filter(pk=occurrence.content_id).values_list("name", flat=True).first()
        if name:
            return name
    return STATION_ARTIST


def library_metadata(leg):
    """(artist, title) for a published leg's Library Track."""
    from zoneinfo import ZoneInfo

    from aircheck.manual.protocol import SCHEDULER_PREFIX
    from aircheck.models import RecordingCoverage, RecordingOccurrence
    from aircheck.scheduling.timeline import station_zone

    recording = leg.recording
    artist, names = STATION_ARTIST, []
    if recording.authority.startswith(SCHEDULER_PREFIX):
        opener = RecordingOccurrence.objects.filter(pk=recording.authority[len(SCHEDULER_PREFIX):]).first()
        joined = [cov.occurrence for cov in RecordingCoverage.objects.filter(recording=recording)
                  .select_related("occurrence").order_by("begun_at", "id")]
        ordered = ([opener] if opener else []) + [o for o in joined if opener is None or o.pk != opener.pk]
        if ordered:
            artist = _program_artist(ordered[0])
        for occurrence in ordered:
            if occurrence.label not in names:
                names.append(occurrence.label)
    if not names:
        try:
            zone = ZoneInfo(recording.applied.get("station_zone") or "")
        except (ValueError, KeyError):
            zone = station_zone()
        names = [f"Manual Aircheck - {recording.requested_at.astimezone(zone):%Y-%m-%d %H:%M}"]
    suffix = (f" (part {leg.ordinal + 1})" if leg.ordinal else "") + (" (recovered)" if leg.recovered else "")
    title = " + ".join(names)
    if len(title) + len(suffix) > TITLE_LIMIT:
        title = title[:TITLE_LIMIT - len(suffix) - 1].rstrip() + "…"
    return artist[:TITLE_LIMIT], title + suffix
