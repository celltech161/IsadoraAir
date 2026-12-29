"""Reports > Media Upload History (docs/MEDIA_UPLOAD_HISTORY.md). Staff only, like every report. The pages and the two
exports only read; the one change they offer is deleting report history, which also needs library.manage_tracks. Accept, hold, release, repair and replacement
go through Media Review's own endpoints, with its permission and its checks."""
from __future__ import annotations

import json
from datetime import timedelta

from django.http import JsonResponse, StreamingHttpResponse
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_http_methods

from authz.evaluator import authorize
from library import views_split
from library.services import bulk_remediation, upload_history, upload_report
from library.views import _reports_permission_check, _require_track_manager

DELETE_MAX = 500
#: How far back the page opens, in calendar days of the station.
DEFAULT_DAYS = 7


def _number(value) -> int:
    try:
        return max(1, int(value))
    except (TypeError, ValueError):
        return 1


@ensure_csrf_cookie
@require_http_methods(["GET"])
def upload_history_page(request):
    return _reports_permission_check(request) or render(request, "library/upload_history.html", {
        "can_manage_tracks": bool(authorize(request.user, "library.manage_tracks")), "opening": _opening_dates(request.GET),
        "split_notice": views_split.notice(request)})


def _opening_dates(params) -> dict:
    """The From and To the page opens with. A link that names a date, also an empty one, or one upload session decides
    for itself. The dates are days of the station's calendar, so a clock change moves neither of them."""
    if "date_from" in params or "date_to" in params or params.get("session"):
        return {name: params.get(name, "") for name in ("date_from", "date_to")}
    today = timezone.localdate()
    return {"date_from": (today - timedelta(days=DEFAULT_DAYS)).isoformat(), "date_to": today.isoformat()}


@require_http_methods(["GET"])
def api_upload_history(request):
    """One page of files, one page of sessions and the counts. ``options=1`` adds what the filters offer."""
    denied = _reports_permission_check(request)
    if denied:
        return denied
    filters = upload_report.clean(request.GET)
    try:
        data = upload_report.page(filters, request.GET.get("sort"), _number(request.GET.get("page")))
        data["summary"] = upload_report.summary(filters)
        data["sessions"] = upload_report.sessions(filters, _number(request.GET.get("session_page")))
    except upload_report.Refused as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    if request.GET.get("options"):
        data["options"] = upload_report.options()
    return JsonResponse(data)


@require_http_methods(["GET"])
def api_upload_history_export(request, kind):
    denied = _reports_permission_check(request)
    if denied:
        return denied
    try:
        filename, lines = upload_report.export(kind, upload_report.clean(request.GET))
    except upload_report.Refused as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    response = StreamingHttpResponse(lines, content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    response["Cache-Control"] = "no-store"
    return response


@require_http_methods(["POST"])
def api_upload_history_delete(request):
    """Report history only: no Track, file, play record, decision, hold or analysis job is touched."""
    denied = _reports_permission_check(request) or _require_track_manager(request)
    if denied:
        return denied
    try:
        ids = [int(value) for value in json.loads(request.body)["sessions"]]
    except (ValueError, KeyError, TypeError):
        return JsonResponse({"error": "A list of sessions is required."}, status=400)
    if not ids or len(ids) > DELETE_MAX:
        return JsonResponse({"error": f"Select between 1 and {DELETE_MAX} sessions."}, status=400)
    return JsonResponse(upload_history.delete_sessions(ids))


@require_http_methods(["POST"])
def api_bulk_remediation(request, step):
    """Bulk Hold or Delete of damaged Tracks: ``select``, ``preview``, then ``apply`` (library.manage_tracks, as for a
    single deletion or decision)."""
    denied = _require_track_manager(request)
    if denied:
        return denied
    try:
        body = json.loads(request.body)
        if not isinstance(body, dict):
            raise ValueError
    except ValueError:
        return JsonResponse({"error": "Invalid request."}, status=400)
    try:
        if step == "select":
            return JsonResponse(bulk_remediation.select(body.get("selection")))
        action = body.get("action")
        if step == "preview":
            ids = body.get("ids")
            if not isinstance(ids, list) or not ids or not all(type(value) is int and value > 0 for value in ids):
                raise bulk_remediation.Refused("Nothing is selected.")
            return JsonResponse({"tracks": bulk_remediation.preview(action, ids, request.user)})
        if step == "apply":
            tokens = body.get("tokens")
            if not isinstance(tokens, list) or not tokens or not all(isinstance(value, str) for value in tokens):
                raise bulk_remediation.Refused("Preview the selection first.")
            # The number the operator confirmed on screen for this request.
            if body.get("count") != len(tokens):
                raise bulk_remediation.Refused("The number of Tracks does not match the confirmation.", 409)
            return JsonResponse({"results": bulk_remediation.apply(
                action, tokens, request.user, need=body.get("need", "replace"), reason=body.get("reason", ""))})
    except bulk_remediation.Refused as exc:
        return JsonResponse({"error": str(exc)}, status=exc.status)
    return JsonResponse({"error": "Unknown step."}, status=404)
