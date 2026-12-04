"""Plain-language descriptions of rules and occurrences for operators."""
from datetime import time

DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def minute_text(minute):
    return time(minute // 60, minute % 60).strftime("%-I:%M %p") if minute is not None else "?"


def describe_rule(rule):
    verb = "Do not record" if rule.action == "skip" else "Record"
    mode = " (follow clock)" if rule.mode == "clock" and rule.kind != "clock" and rule.action == "record" else ""
    if rule.kind == "occurrence":
        scope = f"the program at {minute_text(rule.start_minute)} on {rule.date:%a %b %-d, %Y}"
    elif rule.kind == "weekly":
        scope = f"the program at {minute_text(rule.start_minute)} every {DAYS[rule.weekday]}"
    elif rule.kind == "rotation":
        scope = f"every airing of Rotation “{rule.rotation.name if rule.rotation_id else '?'}”"
    elif rule.kind == "playlist":
        scope = f"every airing of Playlist “{rule.playlist.name if rule.playlist_id else '?'}”"
    elif rule.kind == "clock":
        window = f"{rule.clock_start:%-I:%M %p}–{rule.clock_end:%-I:%M %p}" if rule.clock_start and rule.clock_end else "?"
        days = f"on {rule.date:%a %b %-d, %Y}" if rule.date else "every " + ", ".join(DAYS[d][:3] for d in sorted(rule.weekdays or []))
        scope = f"the clock window {window} {days}"
    else:
        scope = f"anything on {rule.date:%a %b %-d, %Y}" if rule.date else "a date"
    text = f"{verb} {scope}{mode}"
    if rule.parent_id:
        text += " — exception to rule #%s" % rule.parent_id
    if rule.label:
        text += f" as “{rule.label}”"
    return text
