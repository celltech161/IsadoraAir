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
