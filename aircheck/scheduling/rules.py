"""Recording rule validation and precedence."""
from django.core.exceptions import ValidationError

LEVEL_OCCURRENCE = 3
LEVEL_POSITION = 2
LEVEL_CONTENT = 1


def level(rule):
    """Precedence of a rule at one occurrence: specific beats recurring beats content-wide."""
    if rule.kind == "occurrence" or (rule.kind == "clock" and rule.date is not None):
        return LEVEL_OCCURRENCE
    if rule.kind in ("weekly", "clock", "date"):
        return LEVEL_POSITION
    return LEVEL_CONTENT


def validate_rule(rule):
    errors = {}
    kind = rule.kind
    need = {"occurrence": ("date", "start_minute"), "weekly": ("weekday", "start_minute"),
            "rotation": ("rotation",), "playlist": ("playlist",), "clock": ("clock_start", "clock_end"),
            "date": ("date",)}.get(kind)
    if need is None:
        raise ValidationError({"kind": "Choose what to record."})
    for field in need:
        if getattr(rule, field if field not in ("rotation", "playlist") else f"{field}_id") is None:
            errors[field] = "This field is required for this kind of rule."
    allowed = set(need) | {"date"} if kind == "clock" else set(need)
    for field in ("date", "weekday", "start_minute", "rotation", "playlist", "clock_start", "clock_end"):
        value = getattr(rule, field if field not in ("rotation", "playlist") else f"{field}_id")
        if value is not None and field not in allowed:
            errors[field] = "This field does not apply to this kind of rule."
    weekdays = rule.weekdays or []
    if not isinstance(weekdays, list) or any(type(d) is not int or not 0 <= d <= 6 for d in weekdays) \
            or len(set(weekdays)) != len(weekdays):
        errors["weekdays"] = "Weekdays are 0 (Monday) to 6 (Sunday), each at most once."
    elif kind == "clock":
        if (rule.date is None) == (not weekdays):
            errors["weekdays"] = "A clock window runs on one date or on chosen weekdays."
        if rule.clock_start is not None and rule.clock_start == rule.clock_end:
            errors["clock_end"] = "The window must not start and end at the same time."
        if rule.mode != "clock":
            errors["mode"] = "A standalone clock window always follows the clock."
    elif weekdays:
        errors["weekdays"] = "Weekdays apply only to clock windows."
    for field in ("clock_start", "clock_end"):
        value = getattr(rule, field)
        if value is not None and (value.second or value.microsecond):
            errors[field] = "Use whole minutes."
    if rule.action == "skip":
        if rule.parent_id is not None:
            parent = rule.parent
            if parent.action != "record" or parent.parent_id is not None:
                errors["parent"] = "An exception belongs to a recording rule."
            if kind not in ("occurrence", "weekly", "date") and not (kind == "clock" and rule.date):
                errors["kind"] = "An exception names a date or a schedule position."
        if rule.library != "inherit":
            errors["library"] = "Library preference applies to recording rules."
    else:
        if rule.parent_id is not None:
            errors["parent"] = "Only an exception has a parent rule."
        if kind == "date":
            errors["kind"] = "A whole date can only be excluded."
    if errors:
        raise ValidationError(errors)
