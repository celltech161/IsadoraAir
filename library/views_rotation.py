"""Reports > New Music Performance and Category Health (docs/ROTATION_WEIGHTS.md), for staff like every report; and the change that
makes existing Tracks new music, or ends that, which needs library.manage_tracks."""
import json

from django.http import JsonResponse, StreamingHttpResponse
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_http_methods

from authz.evaluator import authorize
from library.models import Category, RotationPolicy
from library.services import category_health, new_music, new_music_report
from library.views import _reports_permission_check, _require_track_manager


@ensure_csrf_cookie
@require_http_methods(["GET"])
def new_music_page(request):
    return _reports_permission_check(request) or render(request, "library/new_music.html", {
        "categories": Category.objects.filter(kind__code="music").order_by("name"), "states": new_music_report.states(RotationPolicy.load_or_default().promotion),
        "can_manage_tracks": bool(authorize(request.user, "library.manage_tracks"))})


@require_http_methods(["GET"])
def api_new_music(request):
    if denied := _reports_permission_check(request):
        return denied
    number = request.GET.get("page", "1")
    try:
        return JsonResponse(new_music_report.page(new_music_report.clean(request.GET), int(number) if number.isdecimal() else 1))
    except new_music_report.Refused as exc:
        return JsonResponse({"error": str(exc)}, status=400)


@require_http_methods(["GET"])
def api_new_music_export(request):
    if denied := _reports_permission_check(request):
        return denied
    try:
        filters = new_music_report.clean(request.GET)
    except new_music_report.Refused as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    response = StreamingHttpResponse(new_music_report.export(filters), content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="new-music-{timezone.localdate().isoformat()}.csv"'
    response["Cache-Control"] = "no-store"
    return response


@require_http_methods(["GET"])
def category_health_page(request):
    return _reports_permission_check(request) or render(request, "library/category_health.html", {
        "report": category_health.report(everything=request.GET.get("all") == "1"), "everything": request.GET.get("all") == "1"})


@require_http_methods(["POST"])
def api_new_music_change(request):
    if denied := _require_track_manager(request):
        return denied
    try:
        body = json.loads(request.body)
        change = {"enroll": new_music.enroll, "end": new_music.end}[body["action"]]
    except (ValueError, KeyError, TypeError):
        return JsonResponse({"error": "Invalid request"}, status=400)
    try:
        return JsonResponse({"ok": True, **change(body.get("ids"), user=request.user)})
    except new_music.Refused as exc:
        return JsonResponse({"error": str(exc)}, status=400)
