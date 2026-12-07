"""Resolve recording rules to concrete program occurrences.

A program occurrence is one run (see timeline): its identity is the program
source plus the run's nominal start, never a log item, a title or an hour, so
every rule that selects the same airing names the same occurrence and it is
recorded once. A standalone clock window is its own occurrence, identified by
its window.

Precedence at one occurrence (rules.level): a specific occurrence beats a
weekly position, which beats an every-airing Rotation/Playlist rule. A skip
suppresses records at its own level and below; a skip with a parent suppresses
only that parent (a date or position exception). The highest remaining record
wins and decides the timing mode, Library preference and label; every
contributing record rule is kept with the occurrence.
"""
from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from aircheck.scheduling import rules as rule_levels
from aircheck.scheduling.timeline import UTC, program_runs, station_zone, to_utc

NAMESPACE = uuid.UUID("6c4f3c64-5d2b-4ad1-9a43-2b1c8e0f7a10")


def occurrence_id(key):
    return uuid.uuid5(NAMESPACE, key)


@dataclass
class Candidate:
    key: str
    mode: str
    content_kind: str
    content_id: int | None
    label: str
    provenance: str
    nominal_start: datetime
    nominal_end: datetime
    rule: object
    rule_ids: list
    library: str
    excluded_by: list = field(default_factory=list)
    truncated: bool = False
    notes: list = field(default_factory=list)
    schedule_key: str | None = None
    # Release D (D4): what the label is made of. ``program`` is the Rotation or
    # Playlist that airs ("Clock recording" for a standalone window);
    # ``generated`` is True when no rule supplied a custom Program Name, so the
    # label is "<program> - <station-local date of this occurrence>".
    program: str = ""
    generated: bool = False

    @property
    def id(self):
        return occurrence_id(self.key)

    @property
    def identity(self):
        """The durable naming identity stored with an occurrence (``evidence["name"]``)."""
        return {"program": self.program[:160], "generated": self.generated}

    @property
    def recorded(self):
        return self.rule is not None


def _local_dates(start, end, zone):
    day = (start - timedelta(days=1)).astimezone(zone).date()
    last = (end + timedelta(days=1)).astimezone(zone).date()
    while day <= last:
        yield day
        day += timedelta(days=1)


def _position_instants(rule, start, end, zone):
    """UTC instants named by an occurrence/weekly position rule near [start, end)."""
    if rule.kind == "occurrence":
        yield to_utc(rule.date, rule.start_minute, zone)
    elif rule.kind == "weekly":
        for day in _local_dates(start, end, zone):
            if day.weekday() == rule.weekday:
                yield to_utc(day, rule.start_minute, zone)


def clock_window(day, rule, zone):
    start_minute = rule.clock_start.hour * 60 + rule.clock_start.minute
    end_minute = rule.clock_end.hour * 60 + rule.clock_end.minute
    begin = to_utc(day, start_minute, zone)
    finish = to_utc(day + timedelta(days=1) if end_minute <= start_minute else day, end_minute, zone)
    if finish <= begin:                         # an ambiguous end before the start: its later occurrence
        finish += timedelta(hours=1)
    return begin, finish


def _clock_windows(rule, start, end, zone):
    days = [rule.date] if rule.date else [d for d in _local_dates(start, end, zone) if d.weekday() in rule.weekdays]
    for day in days:
        begin, finish = clock_window(day, rule, zone)
        if finish > start and begin < end:
            yield day, begin, finish


def _skip_applies(skip, *, run=None, window=None, zone):
    """Does a skip's own scope (date, position, content) cover this occurrence?"""
    begin = run.start if run is not None else window[0]
    if skip.kind == "date":
        return begin.astimezone(zone).date() == skip.date
    if skip.kind == "clock":
        return window is not None and begin.astimezone(zone).date() == skip.date
    if skip.kind in ("occurrence", "weekly"):
        for instant in _position_instants(skip, begin - timedelta(days=2), begin + timedelta(days=2), zone):
            if run is not None and run.start <= instant < run.end:
                return True
            if window is not None and instant == window[0]:
                return True
        return False
    if skip.kind in ("rotation", "playlist"):
        return run is not None and run.content == (skip.kind, skip.rotation_id or skip.playlist_id)
    return False


def _decide(records, skips, *, run=None, window=None, zone):
    """(winner or None, contributing record ids, ids of skips that excluded something)."""
    alive = {rule.pk: rule for rule in records}
    excluded = []
    for skip in skips:
        if not _skip_applies(skip, run=run, window=window, zone=zone):
            continue
        if skip.parent_id is not None:
            if alive.pop(skip.parent_id, None) is not None:
                excluded.append(skip.pk)
        else:
            level = rule_levels.level(skip)
            removed = [pk for pk, rule in alive.items() if rule_levels.level(rule) <= level]
            for pk in removed:
                alive.pop(pk)
            if removed:
                excluded.append(skip.pk)
    if not alive:
        return None, [], excluded
    winner = sorted(alive.values(), key=lambda r: (-rule_levels.level(r), r.pk))[0]
    return winner, sorted(alive), excluded


def _slug(text):
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", text).strip("-._")
    return cleaned[:48] or "Program"


CLOCK_PROGRAM = "Clock recording"


def default_name(program, nominal_start, zone=None):
    """Release D (D4): the generated Program Name, "<Rotation or Playlist> - YYYY-MM-DD".

    The date is the station-local date of this occurrence's nominal start, so a
    recurring rule names each airing by its own day (DST and midnight included).
    """
    zone = zone or station_zone()
    return f"{program} - {nominal_start.astimezone(zone).date().isoformat()}"


def naming_identity(row):
    """(program, generated) for a Candidate or a persisted occurrence.

    Occurrences created before Release D carry no identity: their label is used
    unchanged, exactly as before.
    """
    if isinstance(row, Candidate):
        return row.program, row.generated
    identity = (getattr(row, "evidence", None) or {}).get("name") or {}
    if identity.get("generated") is True and identity.get("program"):
        return str(identity["program"]), True
    return None, False


def recording_name(candidate, zone=None):
    """A safe file-name prefix: program and local start. The recorder appends the recording ID.

    A generated name already ends in the date, so the file name is built from
    the program itself and carries the local date and time exactly once.
    """
    zone = zone or station_zone()
    when = candidate.nominal_start.astimezone(zone).strftime("%Y%m%d-%H%M")
    program, generated = naming_identity(candidate)
    return f"{_slug(program if generated else candidate.label)}-{when}"


def _reuse_occurrences(candidates):
    """Keep a persisted identity for an unambiguous edit to the same airing."""
    from aircheck.models import RecordingOccurrence

    if not candidates:
        return
    keys = {candidate.key for candidate in candidates}
    rows = list(RecordingOccurrence.objects.filter(
        nominal_start__lt=max(candidate.nominal_end for candidate in candidates),
        nominal_end__gt=min(candidate.nominal_start for candidate in candidates)))
    existing_keys = {row.key for row in rows} & keys
    unmatched = [(row, set(row.rule_ids)) for row in rows if row.key not in keys]
    matches = {}
    counts = {}
    for candidate in candidates:
        if candidate.key in existing_keys:
            continue
        for row, rule_ids in unmatched:
            if row.nominal_end <= candidate.nominal_start or row.nominal_start >= candidate.nominal_end:
                continue
            if not rule_ids.intersection(candidate.rule_ids):
                continue
            if (row.content_kind, row.content_id) != (candidate.content_kind, candidate.content_id):
                same_position = (candidate.rule.kind in ("occurrence", "weekly")
                                 and candidate.nominal_start == row.nominal_start
                                 and row.state in ("scheduled", "superseded", "cancelled"))
                if not same_position:
                    continue
            matches.setdefault(candidate.key, []).append(row)
            counts[row.pk] = counts.get(row.pk, 0) + 1
    for candidate in candidates:
        prior = matches.get(candidate.key, [])
        if candidate.key not in existing_keys and len(prior) == 1 and counts[prior[0].pk] == 1:
            candidate.schedule_key, candidate.key = candidate.key, prior[0].key


def resolve(start, end, *, rules=None, zone=None, include_excluded=False, all_runs=None):
    """Occurrences overlapping [start, end) that the enabled rules select.

    With ``include_excluded``, occurrences that a rule matched but an
    exception or skip suppressed are returned too, with ``rule`` None and
    ``excluded_by`` naming the skips, so operators can see them.
    """
    from aircheck.models import RecordingRule

    zone = zone or station_zone()
    if rules is None:
        rules = list(RecordingRule.objects.filter(enabled=True).select_related("rotation", "playlist", "parent"))
    rules = [rule for rule in rules if rule.enabled and (rule.parent_id is None or rule.parent.enabled)]
    records = [rule for rule in rules if rule.action == "record"]
    skips = [rule for rule in rules if rule.action == "skip"]
    found = []
    program_records = [rule for rule in records if rule.kind in ("occurrence", "weekly", "rotation", "playlist")]
    if program_records:
        all_runs = [run for run in (all_runs if all_runs is not None else program_runs(start, end, zone=zone))
                    if run.end > start and run.start < end]
        matches = {}
        for rule in program_records:
            if rule.kind in ("rotation", "playlist"):
                target = (rule.kind, rule.rotation_id if rule.kind == "rotation" else rule.playlist_id)
                for run in all_runs:
                    if run.content == target:
                        matches.setdefault(run.key, (run, []))[1].append(rule)
            else:
                for instant in _position_instants(rule, start, end, zone):
                    for run in all_runs:
                        if run.content is not None and run.start <= instant < run.end:
                            matches.setdefault(run.key, (run, []))[1].append(rule)
        for key, (run, matched) in matches.items():
            winner, contributing, excluded = _decide(matched, skips, run=run, zone=zone)
            if winner is None and not include_excluded:
                continue
            mode = winner.mode if winner else "program"
            notes = []
            if run.start_provenance == "unverified" and mode == "program":
                # The aired log predates provenance: its items cannot be attributed
                # to this program, so the schedule's nominal window is recorded instead.
                mode = "clock"
                notes.append("provenance_unavailable")
            program = run.name or "Program"
            custom = winner.label if winner and winner.label else ""
            label = custom or default_name(program, run.start, zone)
            found.append(Candidate(key=key, mode=mode, content_kind=run.kind or "", content_id=run.content_id,
                                   label=label, program=program, generated=not custom,
                                   provenance=run.start_provenance, nominal_start=run.start,
                                   nominal_end=run.end, rule=winner, rule_ids=contributing,
                                   library=winner.library if winner else "inherit", excluded_by=excluded,
                                   truncated=run.truncated, notes=notes))
    windows = {}
    for rule in records:
        if rule.kind != "clock":
            continue
        for day, begin, finish in _clock_windows(rule, start, end, zone):
            key = f"clock|{begin.astimezone(UTC).isoformat()}|{finish.astimezone(UTC).isoformat()}"
            windows.setdefault(key, ((begin, finish), []))[1].append(rule)
    for key, (window, matched) in windows.items():
        winner, contributing, excluded = _decide(matched, skips, window=window, zone=zone)
        if winner is None and not include_excluded:
            continue
        custom = winner.label if winner and winner.label else ""
        label = custom or default_name(CLOCK_PROGRAM, window[0], zone)
        found.append(Candidate(key=key, mode="clock", content_kind="", content_id=None, label=label,
                               program=CLOCK_PROGRAM, generated=not custom,
                               provenance="clock", nominal_start=window[0], nominal_end=window[1], rule=winner,
                               rule_ids=contributing, library=winner.library if winner else "inherit",
                               excluded_by=excluded))
    _reuse_occurrences([candidate for candidate in found if candidate.recorded])
    found.sort(key=lambda c: (c.nominal_start, c.key))
    return found
