"""Per-rule Library preference for scheduled recordings (decision D3).

A scheduled recording is published exactly like a manual one; only whether it
is offered to the Library may differ. The occurrence that opened the
recording decides: "on" or "off" overrides the station setting captured at
Start, "inherit" keeps it. Manual recordings always keep the station setting.
"""


def register_library(recording):
    from aircheck.models import RecordingCoverage

    station = bool(recording.applied.get("register_library"))
    preference = (RecordingCoverage.objects.filter(recording=recording, role="opened")
                  .order_by("begun_at").values_list("occurrence__library", flat=True).first())
    if preference == "on":
        return True
    if preference == "off":
        return False
    return station
