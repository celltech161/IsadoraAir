"""The Split Track editor and its requests (docs/TRACK_SPLITTING.md). Only a request is recorded here; the background
analyzer cuts, checks and publishes."""
import os

from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_http_methods

from library.models import Category, MediaRemediation, Track
from library.services import analysis_backend, media_remediation, track_split
from library.views import _optional_json, _ranged_audio, _require_track_manager


@ensure_csrf_cookie
@require_http_methods(["GET"])
def track_split_page(request, pk):
    denied = _require_track_manager(request)
    if denied is not None:
        return denied
    track = get_object_or_404(Track.objects.select_related("artist", "category"), pk=pk)
    categories = [{"id": c.pk, "code": c.code, "name": c.name} for c in Category.objects.order_by("name")
                  if analysis_backend.for_category_code(c.code) == "d4p"]
    return render(request, "library/track_split.html", {"track": track, "categories": categories})


@require_http_methods(["GET", "POST"])
def api_track_split(request, pk):
    """GET: the Track, what uses it, the suggested boundaries and the latest split. POST: ``action`` stage, approve or
    cancel."""
    denied = _require_track_manager(request)
    if denied is not None:
        return denied
    status = 200
    if request.method == "POST":
        body = _optional_json(request)
        if not body:
            return JsonResponse({"error": "Invalid request"}, status=400)
        action, operation = body.get("action"), body.get("operation")
        try:
            if action == "stage":
                track_split.request(pk, request.user, body)
            elif action not in ("approve", "cancel") or type(operation) is not int:
                return JsonResponse({"error": "Invalid request"}, status=400)
            else:
                get_object_or_404(MediaRemediation, pk=operation, track_id=pk, kind=MediaRemediation.Kind.SPLIT)
                if action == "approve":
                    media_remediation.approve(pk, operation, user=request.user, token=body.get("token"), split=body)
                else:
                    media_remediation.cancel(pk, operation, user=request.user)
        except media_remediation.Refused as exc:
            return JsonResponse({"error": str(exc)}, status=exc.status)
        status = 202
    track = Track.objects.select_related("artist", "album", "genre", "category").filter(pk=pk).first()
    if track is None:
        return JsonResponse({"error": "The Track no longer exists."}, status=404)
    return JsonResponse(track_split.page_state(track), status=status)


@require_http_methods(["GET"])
def api_track_split_audio(request, pk, operation, part):
    """Listen to a prepared part before it is applied."""
    denied = _require_track_manager(request)
    if denied is not None:
        return denied
    if part not in track_split.PARTS:
        raise Http404
    op = get_object_or_404(MediaRemediation, pk=operation, track_id=pk, kind=MediaRemediation.Kind.SPLIT,
                           state=MediaRemediation.State.READY)
    try:
        source = open(track_split.candidate_of(op, part), "rb")
    except OSError:
        return JsonResponse({"error": "The prepared file is no longer there."}, status=404)
    return _ranged_audio(request, source, 0, os.fstat(source.fileno()).st_size, "audio/flac")
