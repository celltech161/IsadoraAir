"""Reading Media Upload History (docs/MEDIA_UPLOAD_HISTORY.md): filters, counts, rows and the two CSV exports.

Everything comes from the database: the compact summaries the background analyzer keeps, and current Track, decision and
repair rows. No audio or waveform file is opened and nothing is checked, changed or queued. The only file system access is
the status of the files of accepted Tracks on the page being shown."""
from __future__ import annotations

import csv
from datetime import date, datetime, time, timedelta

from django.contrib.postgres.aggregates import ArrayAgg
from django.db.models import (BooleanField, Case, CharField, Count, Exists, F, IntegerField, OuterRef, Q, Subquery,
                              Value, When)
from django.db.models.functions import Coalesce, Lower
from django.utils import timezone

from library.models import MediaRemediation, MediaReview, Track, UploadItem, UploadSession
from library.services import audio_identity, media_review, upload_history
from library.services.track_csv_export import CSV_BOM, format_duration, spreadsheet_safe

R, A, C, H = UploadItem.Result, UploadItem.Analysis, UploadItem.Condition, UploadItem.Hidden

PAGE_SIZE = 50
SESSION_PAGE_SIZE = 10
NOT_IMPORTED = (R.REJECTED, R.FAILED, R.NOT_RECEIVED)

#: Query parameter -> what it filters. The chips of the summary set the ones in CHIPS, so the counts ignore those.
FILTERS = ("date_from", "date_to", "session", "uploader", "q", "category", "format", "source",
           "result", "analysis", "condition", "finding", "disposition", "hidden", "ready", "duplicate")
CHIPS = ("result", "analysis", "condition", "finding", "disposition", "hidden", "ready", "duplicate")

#: The one date of a file, for showing, filtering and sorting: when it was imported; for a file that was not, when the
#: upload that named it was listed.
DATED = Coalesce("imported_at", "created_at")

SORTS = {
    "uploaded": ("dated", "id"), "artist": ("sort_artist", "sort_title", "id"),
    "title": ("sort_title", "sort_artist", "id"), "album": ("sort_album", "sort_artist", "sort_title", "id"),
    "format": ("format", "sort_artist", "id"), "duration": ("duration_seconds", "id"),
    "category": ("cur_category", "sort_artist", "id"), "condition": ("severity", "sort_artist", "id"),
    "disposition": ("disposition", "sort_artist", "id"), "ready": ("ready", "sort_artist", "id"),
}
DEFAULT_SORT = "-uploaded"

DISPOSITIONS = {
    "held": "On Hold", "accepted": "Accepted as-is", "resolved": "Resolved", "repaired": "Repaired",
    "replaced": "Replaced", "deleted": "Track deleted", "none": "",
}
RESULT_LABELS = dict(R.choices)
HIDDEN_LABELS = dict(H.choices)


class Refused(ValueError):
    pass


def clean(params) -> dict:
    """The filters that are set, as strings."""
    return {name: str(params.get(name, "")).strip()[:200] for name in FILTERS if str(params.get(name, "")).strip()}


def _day(value) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise Refused("A date is written YYYY-MM-DD.")


def date_range(rows, filters, field):
    """Whole days of the station's time zone."""
    zone = timezone.get_current_timezone()
    if "date_from" in filters:
        start = datetime.combine(_day(filters["date_from"]), time.min, zone)
        rows = rows.filter(**{f"{field}__gte": start})
    if "date_to" in filters:
        end = datetime.combine(_day(filters["date_to"]) + timedelta(days=1), time.min, zone)
        rows = rows.filter(**{f"{field}__lt": end})
    return rows


#: Whether the Track still exists. Not ``track__pk``: the reference has no database constraint, and Django answers that from
#: the entry's own column without looking for the row.
THERE = Q(track__filepath__isnull=False)


def annotated():
    """Every entry with what is current: the Track's own details while it exists, else as imported."""
    there = THERE

    def current(path, snapshot):
        return Case(When(there, then=Coalesce(path, Value(""))), default=F(snapshot), output_field=CharField())
    decision = MediaReview.objects.filter(track_id=OuterRef("track_id"), current=True)
    repair = MediaRemediation.objects.filter(track_id=OuterRef("track_id"), state="completed",
                                             finished_at__gt=OuterRef("imported_at")).order_by("-finished_at")
    rows = UploadItem.objects.annotate(
        dated=DATED,
        cur_title=Case(When(there, then=F("track__title")), When(result=R.IMPORTED, then=F("title")),
                       default=F("original_filename"), output_field=CharField()),
        cur_artist=current("track__artist__name", "artist_name"),
        cur_album=current("track__album__title", "album_title"),
        cur_category=current("track__category__code", "category_code"),
        cur_genre=current("track__genre__name", "genre_name"),
        ready=Case(When(there, then=F("track__ready2air")), default=Value(None), output_field=BooleanField()),
        decision=Coalesce(Subquery(decision.values("decision")[:1]), Value("")),
        repair_kind=Coalesce(Subquery(repair.values("kind")[:1]), Value("")),
    ).annotate(
        sort_title=Lower("cur_title"), sort_artist=Lower("cur_artist"), sort_album=Lower("cur_album"),
        disposition=Case(
            When(~Q(result=R.IMPORTED), then=Value("none")),
            When(track__filepath__isnull=True, then=Value("deleted")),
            When(decision="held", then=Value("held")),
            When(decision="accepted", then=Value("accepted")),
            When(repair_kind="replace", then=Value("replaced")),
            When(repair_kind="repair", then=Value("repaired")),
            When(decision="resolved", then=Value("resolved")),
            default=Value("none"), output_field=CharField()),
        severity=Case(
            When(Q(condition=C.DAMAGED), then=Value(0)), When(Q(condition=C.NEEDS_REVIEW), then=Value(1)),
            When(Q(condition=C.UNKNOWN), then=Value(2)), When(Q(condition=C.EXCELLENT), then=Value(4)),
            When(result__in=NOT_IMPORTED, then=Value(5)), default=Value(3), output_field=IntegerField()),
    )
    return rows


def filtered(filters, *, skip=()):
    rows = annotated()
    wanted = {name: value for name, value in filters.items() if name not in skip}
    rows = date_range(rows, wanted, "dated")
    if "session" in wanted:
        rows = rows.filter(session__key=_key(wanted["session"]))
    if "uploader" in wanted:
        rows = rows.filter(session__uploaded_by_name=wanted["uploader"])
    if "source" in wanted:
        rows = rows.filter(session__source=wanted["source"])
    if "q" in wanted:
        q = wanted["q"]
        rows = rows.filter(Q(cur_artist__icontains=q) | Q(cur_title__icontains=q) | Q(cur_album__icontains=q)
                           | Q(original_filename__icontains=q))
    if "category" in wanted:
        rows = rows.filter(cur_category=wanted["category"])
    if "format" in wanted:
        rows = rows.filter(format=wanted["format"])
    if "result" in wanted:
        value = wanted["result"]
        rows = rows.filter(result__in=NOT_IMPORTED) if value == "not_imported" else rows.filter(result=value)
    if "analysis" in wanted:
        value = wanted["analysis"]
        rows = rows.filter(result=R.IMPORTED, analysis=value)
        if value == A.PENDING:
            rows = rows.filter(track__filepath__isnull=False)
    if "condition" in wanted:
        value = wanted["condition"]
        rows = rows.filter(result=R.IMPORTED)
        rows = rows.filter(_pending()) if value == C.ANALYZING else rows.filter(condition=value)
    if "finding" in wanted:
        rows = rows.filter(codes__contains=[wanted["finding"]])
    if "disposition" in wanted:
        value = wanted["disposition"]
        rows = rows.filter(result=R.IMPORTED, disposition=value)
    if "hidden" in wanted:
        rows = rows.filter(hidden_state=wanted["hidden"])
    if "ready" in wanted:
        rows = rows.filter(result=R.IMPORTED, ready=wanted["ready"] == "yes")
    if "duplicate" in wanted:
        rows = rows.filter(duplicate_of__isnull=False)
    return rows


def _key(value):
    import uuid
    try:
        return uuid.UUID(value)
    except ValueError:
        raise Refused("Unknown upload session.")


def _pending() -> Q:
    """Imported, still there and not yet qualified."""
    return Q(condition__in=("", C.ANALYZING), track__filepath__isnull=False)


def summary(filters) -> dict:
    """The counts above the table, in one query. They ignore the filters the counts themselves set."""
    rows = filtered(filters, skip=CHIPS)
    imported = Q(result=R.IMPORTED)

    def count(condition=None):
        return Count("pk", filter=condition)
    return rows.aggregate(
        submitted=count(), imported=count(imported),
        excellent=count(imported & Q(condition=C.EXCELLENT)), review=count(imported & Q(condition=C.NEEDS_REVIEW)),
        damaged=count(imported & Q(condition=C.DAMAGED)), unknown=count(imported & Q(condition=C.UNKNOWN)),
        analyzing=count(imported & _pending()),
        # Deleted before it was qualified: in none of the five above.
        deleted_unqualified=count(imported & Q(condition__in=("", C.ANALYZING), track__filepath__isnull=True)),
        not_imported=count(Q(result__in=NOT_IMPORTED)), uploading=count(Q(result=R.PENDING)),
        hidden=count(Q(hidden_state=H.FOUND)), duplicates=count(Q(duplicate_of__isnull=False)),
        deleted=count(imported & Q(track__filepath__isnull=True)))


# --------------------------------------------------------------- rows

def _accepted_changed(items) -> set:
    """Of the accepted rows of one page: those whose file is no longer the one the decision was made for. A file status
    per row; the full answer is Media Review's, on the Track."""
    wanted = {item.track_id: item for item in items if item.disposition == "accepted"}
    changed = set()
    for review in MediaReview.objects.filter(track_id__in=wanted, current=True):
        witness = audio_identity.stat_source(wanted[review.track_id].track.filepath)
        if not any(audio_identity.same_witness(known, witness) for known in (review.source, review.verified_source)):
            changed.add(review.track_id)
    return changed


def _same_now(items) -> set:
    """Of one page: the entries whose file, and the file it was found the same as, are both still the ones that were
    compared, so that they are the same now. A file status each; nothing is read."""
    claimed = [item for item in items if item.duplicate_source and item.track_id and item.track]
    paths = dict(Track.objects.filter(pk__in={item.duplicate_of for item in claimed}).values_list("pk", "filepath"))

    def unchanged(witness, path):
        return audio_identity.same_content_witness(witness, audio_identity.stat_source(path))
    return {item.pk for item in claimed
            if item.duplicate_of in paths and unchanged(item.duplicate_source, paths[item.duplicate_of])
            and unchanged(item.imported_source, item.track.filepath)}


def _duplicate(item, same_now) -> dict:
    """What may be said about content imported twice."""
    if not item.duplicate_of:
        state, note = "", ""
    elif item.pk in same_now:
        state, note = "current", f"The same file content as Track {item.duplicate_of}."
    else:
        state, note = "matched", (f"This file matched an earlier import of Track {item.duplicate_of}. They are not known "
                                  "to be the same now: a file was replaced, repaired, converted or deleted since, or the "
                                  "match could not be confirmed.")
    return {"duplicate_of": item.duplicate_of, "duplicate_state": state, "duplicate_note": note}


def _finding(code) -> str:
    if code == upload_history.NOT_RECORDED:
        return "Result not recorded in this report"
    if code == "empty":
        return "Empty file"
    if code == "flac_short":
        return "FLAC holds less audio than it states"
    entry = media_review.FINDINGS.get(code)
    return f"{entry[0]}: {entry[1]}" if entry else code


SPLIT_LABELS = {"kept": "Split: part that kept the Track", "new": "Split: new Track"}


def serialize(item, changed=(), same_now=()) -> dict:
    track = item.track if item.track_id else None
    imported = item.result == R.IMPORTED
    condition = "" if not imported else item.condition if item.condition and item.condition != C.ANALYZING else C.ANALYZING
    if imported and track is None and condition == C.ANALYZING:
        condition = ""
    spans = (item.hidden or {}).get("spans") or []
    return {
        "id": item.pk, "session": str(item.session.key), "uploader": item.session.uploaded_by_name,
        "listed_at": item.created_at.isoformat(), "imported_at": item.imported_at.isoformat() if item.imported_at else None,
        "date": (item.imported_at or item.created_at).isoformat(),
        "filename": item.original_filename, "result": item.result,
        # A part of a split was not uploaded: the label says what it is.
        "result_label": SPLIT_LABELS.get(item.split_role or "") or RESULT_LABELS[item.result], "split_role": item.split_role or "",
        "message": item.message, "track_id": item.track_id if track else None, "was_track_id": item.track_id,
        "title": item.cur_title, "artist": item.cur_artist, "album": item.cur_album, "category": item.cur_category,
        "genre": item.cur_genre, "year": track.year if track else item.year, "format": item.format,
        "duration": track.duration_seconds if track else item.duration_seconds,
        "analysis": item.analysis, "condition": condition,
        "condition_label": media_review.CONDITIONS.get(condition, ""), "summary": item.summary if condition else "",
        "findings": [{"code": code, "label": _finding(code)} for code in item.codes],
        "original": {"condition": item.original_condition,
                     "condition_label": media_review.CONDITIONS.get(item.original_condition, ""),
                     "summary": item.original_summary, "findings": [_finding(code) for code in item.original_codes],
                     "hidden": HIDDEN_LABELS.get(item.original_hidden_state, "")},
        "disposition": item.disposition, "disposition_label": DISPOSITIONS[item.disposition],
        "disposition_stale": item.track_id in changed, "ready": item.ready,
        "hidden": item.hidden_state, "hidden_label": HIDDEN_LABELS.get(item.hidden_state, ""),
        "hidden_spans": spans if track else [],
        "hidden_unverified": item.hidden_state == H.FOUND and not (item.hidden or {}).get("verified"),
        **_duplicate(item, same_now),
    }


def sort_key(value) -> str:
    value = value or DEFAULT_SORT
    return value if value.lstrip("-") in SORTS else DEFAULT_SORT


def order(rows, sort):
    down = sort.startswith("-")
    return rows.order_by(*[F(name).desc(nulls_last=True) if down else F(name).asc(nulls_last=True)
                           for name in SORTS[sort.lstrip("-")]])


def page(filters, sort, number) -> dict:
    sort = sort_key(sort)
    rows = filtered(filters)
    total = rows.count()
    pages = max(1, -(-total // PAGE_SIZE))
    number = min(max(1, number), pages)
    start = (number - 1) * PAGE_SIZE
    # Which entries first, then everything about those: else every column and lookup is worked out for every row that is
    # only skipped, which costs seconds on a late page of a long history.
    ids = list(order(rows, sort).values_list("pk", flat=True)[start:start + PAGE_SIZE])
    found = {item.pk: item for item in rows.filter(pk__in=ids).select_related("session", "track")}
    items = [found[pk] for pk in ids if pk in found]
    changed, same_now = _accepted_changed(items), _same_now(items)
    return {"rows": [serialize(item, changed, same_now) for item in items], "total": total, "page": number, "pages": pages,
            "sort": sort}


def sessions(filters, number) -> dict:
    """The sessions of the date range and uploader, newest first, each with its progress. A session belongs to every day
    one of its files is dated."""
    rows = UploadSession.objects.all()
    if "date_from" in filters or "date_to" in filters:
        files = UploadItem.objects.filter(session=OuterRef("pk"))
        unfiled = date_range(UploadSession.objects.filter(~Exists(files)), filters, "created_at")
        rows = rows.filter(Exists(date_range(files.annotate(dated=DATED), filters, "dated"))
                           | Q(pk__in=unfiled.values("pk")))
    if "uploader" in filters:
        rows = rows.filter(uploaded_by_name=filters["uploader"])
    if "source" in filters:
        rows = rows.filter(source=filters["source"])
    total = rows.count()
    pages = max(1, -(-total // SESSION_PAGE_SIZE))
    number = min(max(1, number), pages)
    start = (number - 1) * SESSION_PAGE_SIZE
    found = list(rows.order_by("-created_at", "-pk")[start:start + SESSION_PAGE_SIZE])
    now = timezone.now()
    return {"rows": [_session(row, counts, now) for row, counts in zip(found, _counts(found))],
            "total": total, "page": number, "pages": pages}


def _counts(found) -> list:
    there = THERE
    imported = Q(result=R.IMPORTED)
    counts = {row["session_id"]: row for row in UploadItem.objects.filter(session__in=found).values("session_id").annotate(
        files=Count("pk"), imported=Count("pk", filter=imported), pending=Count("pk", filter=Q(result=R.PENDING)),
        failed=Count("pk", filter=Q(result=R.FAILED)), rejected=Count("pk", filter=Q(result=R.REJECTED)),
        not_received=Count("pk", filter=Q(result=R.NOT_RECEIVED)),
        duplicates=Count("pk", filter=Q(duplicate_of__isnull=False)),
        analyzing=Count("pk", filter=imported & Q(condition__in=("", C.ANALYZING)) & there),
        hidden_found=Count("pk", filter=Q(hidden_state=H.FOUND)),
        hidden_pending=Count("pk", filter=Q(hidden_state=H.PENDING) & there),
        damaged=Count("pk", filter=imported & Q(condition=C.DAMAGED)),
        review=Count("pk", filter=imported & Q(condition=C.NEEDS_REVIEW)),
        categories=ArrayAgg("category_code", filter=Q(category_code__gt=""), distinct=True, default=Value([])),
    )}
    empty = dict.fromkeys(("files", "imported", "pending", "failed", "rejected", "not_received", "duplicates",
                           "analyzing", "hidden_found", "hidden_pending", "damaged", "review"), 0) | {"categories": []}
    return [counts.get(row.pk, empty) for row in found]


SESSION_STATES = {"uploading": "Uploading", "interrupted": "Upload interrupted", "qualifying": "Analyzing",
                  "incomplete": "Finished, not all uploaded", "complete": "Complete"}


def _session(row, counts, now) -> dict:
    state = upload_history.state_of(row, counts, now)
    return {
        "id": row.pk, "key": str(row.key), "source": row.source, "source_label": row.get_source_display(),
        "uploader": row.uploaded_by_name, "started_at": row.created_at.isoformat(),
        "completed_at": row.closed_at.isoformat() if row.closed_at else None, "note": row.note,
        "selected": row.selected_count, "state": state, "state_label": SESSION_STATES[state],
        "deletable": state not in ("uploading", "qualifying"),
        **{name: counts[name] for name in ("imported", "pending", "failed", "rejected", "not_received", "duplicates",
                                           "analyzing", "hidden_found", "hidden_pending", "damaged", "review",
                                           "categories")},
    }


def options() -> dict:
    """What the filters offer: only values that occur in the history."""
    return {
        "uploaders": list(UploadSession.objects.exclude(uploaded_by_name="").order_by("uploaded_by_name")
                          .values_list("uploaded_by_name", flat=True).distinct()),
        "categories": list(UploadItem.objects.exclude(category_code="").order_by("category_code")
                           .values_list("category_code", flat=True).distinct()),
        "formats": list(UploadItem.objects.exclude(format="").order_by("format")
                        .values_list("format", flat=True).distinct()),
        "findings": [{"code": code, "label": _finding(code)}
                     for code in (*media_review.FINDINGS, "empty", "flac_short", upload_history.NOT_RECORDED)],
    }


# --------------------------------------------------------------- CSV

FULL_HEADERS = ("Session", "Uploaded by", "Source", "Listed for upload", "Imported at", "Original filename", "Artist", "Title", "Album",
                "Genre", "Year", "Category", "Format", "Duration", "Import result", "Import message", "Analysis result",
                "Integrity at import", "Findings at import", "Integrity now", "Findings now", "Hidden track",
                "Hidden track position", "Disposition", "Ready to Air", "Track ID")
ADDS_HEADERS = ("Artist", "Title", "Album", "Genre", "Year", "Category", "Date added")


class _Echo:
    def write(self, value):
        return value


def _clock(seconds) -> str:
    return format_duration(seconds) if seconds is not None else ""


def _local(value) -> str:
    return timezone.localtime(value).strftime("%Y-%m-%d %H:%M:%S")


def _full_row(item):
    row = serialize(item)
    now = media_review.CONDITIONS.get(row["condition"], "")
    hidden = "; ".join(f"quiet from {_clock(s['gap_start'])} for {_clock(s['gap_seconds'])}, audio again at "
                       f"{_clock(s['resumed_at'])}" for s in row["hidden_spans"])
    ready = {True: "Yes", False: "No", None: ""}[row["ready"]]
    analysis = f"{item.get_analysis_display()} ({item.analysis_outcome})" if item.analysis_outcome \
        else item.get_analysis_display() if item.analysis else ""
    return (item.session.pk, row["uploader"], item.session.get_source_display(), _local(item.created_at),
            _local(item.imported_at) if item.imported_at else "", row["filename"], row["artist"], row["title"] if item.result == R.IMPORTED else "", row["album"],
            row["genre"], row["year"], row["category"], row["format"], _clock(row["duration"]), row["result_label"],
            row["message"], analysis, row["original"]["condition_label"], "; ".join(row["original"]["findings"]), now,
            "; ".join(f["label"] for f in row["findings"]), row["hidden_label"], hidden, row["disposition_label"],
            ready, row["was_track_id"])


def _music():
    return Q(track__category__kind__code="music") | Exists(Track.additional_categories.through.objects.filter(
        track_id=OuterRef("track_id"), category__kind__code="music"))


def adds_rows(filters):
    """Imported music that is still in the Library. Only Ready to Air ones unless the Ready to Air filter says ``no``
    or ``any``."""
    wanted = dict(filters)
    ready = wanted.pop("ready", "yes")
    # A split's kept Track is not new music: only the Track the split made counts.
    rows = filtered(wanted).filter(_music(), result=R.IMPORTED, track__filepath__isnull=False).exclude(split_role="kept")
    if ready in ("yes", "no"):
        rows = rows.filter(ready=ready == "yes")
    return order(rows, "artist")


def _adds_row(item):
    return (item.cur_artist, item.cur_title, item.cur_album, item.cur_genre, item.track.year, item.cur_category,
            timezone.localtime(item.imported_at).strftime("%Y-%m-%d"))


def export(kind, filters):
    """(filename, lines). Every matching row, streamed."""
    if kind == "full":
        headers, row_of, rows = FULL_HEADERS, _full_row, order(filtered(filters), "uploaded")
        name = "upload-report"
    elif kind == "adds":
        headers, row_of, rows = ADDS_HEADERS, _adds_row, adds_rows(filters)
        name = "music-adds"
    else:
        raise Refused("Unknown export.")
    rows = rows.select_related("session", "track")
    if "session" in filters:
        session = UploadSession.objects.filter(key=_key(filters["session"])).first()
        name += f"-session-{session.pk}" if session else ""
    elif "date_from" in filters or "date_to" in filters:
        name += f"-{filters.get('date_from', 'start')}-to-{filters.get('date_to', 'now')}"
    else:
        name += f"-{timezone.localdate().isoformat()}"

    def lines():
        writer = csv.writer(_Echo())
        yield CSV_BOM + writer.writerow(headers).encode("utf-8")
        for item in rows.iterator(chunk_size=500):
            yield writer.writerow([spreadsheet_safe(value) for value in row_of(item)]).encode("utf-8")
    return f"{name}.csv", lines()
