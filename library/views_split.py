"""The Split Track editor and its requests (docs/TRACK_SPLITTING.md). Only a request is recorded here; the background
analyzer cuts, checks and publishes."""
import os
import re
from urllib.parse import parse_qsl, urlencode, urlsplit

from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import Resolver404, resolve, reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_http_methods

from authz.evaluator import authorize
from library.models import Category, MediaRemediation, Track
from library.services import analysis_backend, media_remediation, track_split
from library.views import _optional_json, _ranged_audio, _require_track_manager

#: The pages a split is started from, and what the way back is called.
ORIGINS = {"library:track-detail": "Track Detail", "library:upload-history": "Media Upload History",
           "library:reports": "Hidden Track Detection", "library:library-reconciliation": "Media Review"}
NOTICE = "split_done"


def origin(url) -> tuple[str, str]:
    """(address, view name) of the page to go back to, or two empty strings. Only a path on this site that is one of
    ``ORIGINS`` is taken; it is put together again here and never used as it came."""
    url = url or ""
    if len(url) > 2000 or not url.startswith("/") or not url_has_allowed_host_and_scheme(url, allowed_hosts=None):
        return "", ""
    try:
        parts = urlsplit(url)
        name = resolve(parts.path).view_name
    except (Resolver404, ValueError):
        return "", ""
    if name not in ORIGINS:
        return "", ""
    query = urlencode([(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True) if key != NOTICE])
    fragment = parts.fragment if re.fullmatch(r"[\w-]{1,40}", parts.fragment) else ""
    return parts.path + (f"?{query}" if query else "") + (f"#{fragment}" if fragment else ""), name


def notice(request) -> dict | None:
    """The finished split a page was returned to from, for ``library/_split_notice.html``."""
    value = request.GET.get(NOTICE, "")
    if not re.fullmatch(r"[0-9]{1,18}", value) or not authorize(request.user, "library.manage_tracks"):
        return None
    op = MediaRemediation.objects.filter(pk=int(value), kind=MediaRemediation.Kind.SPLIT,
                                         state=MediaRemediation.State.COMPLETED).first()
    if op is None:
        return None
    tracks = Track.objects.select_related("artist").in_bulk(op.result["tracks"].values())
    return {"operation": op, "both_new": op.result["keep"] == "new",
            "parts": [{"label": label, "id": op.result["tracks"][part], "track": tracks.get(op.result["tracks"][part])}
                      for part, label in (("a", "First part"), ("b", "Second part"))]}


@require_http_methods(["GET"])
def track_split_done(request, pk, operation):
    """Where the operator goes once a split is complete: the page they came from, with ``notice``. Changes nothing, so it
    can be opened again; for a split that is not complete it leads back to the split."""
    denied = _require_track_manager(request)
    if denied is not None:
        return denied
    op = get_object_or_404(MediaRemediation, pk=operation, track_id=pk, kind=MediaRemediation.Kind.SPLIT)
    back, name = origin(request.GET.get("return"))
    if op.state != MediaRemediation.State.COMPLETED:
        return redirect(reverse("library:track-split", args=[pk]) + (f"?{urlencode({'return': back})}" if back else ""))
    if not back or name == "library:track-detail":       # the Track that was kept, else the first of the two new ones
        made = op.result["tracks"]
        wanted = [pk if op.result["keep"] != "new" else made["a"], made["a"], made["b"]]
        there = set(Track.objects.filter(pk__in=wanted).values_list("pk", flat=True))
        shown = next((number for number in wanted if number in there), None)
        back = reverse("library:track-detail", args=[shown]) if shown else reverse("library:library")
    path, mark, fragment = back.partition("#")
    return redirect(f"{path}{'&' if '?' in path else '?'}{NOTICE}={op.pk}{mark}{fragment}")


@ensure_csrf_cookie
@require_http_methods(["GET"])
def track_split_page(request, pk):
    denied = _require_track_manager(request)
    if denied is not None:
        return denied
    track = get_object_or_404(Track.objects.select_related("artist", "category"), pk=pk)
    categories = [{"id": c.pk, "code": c.code, "name": c.name} for c in Category.objects.order_by("name")
                  if analysis_backend.for_category_code(c.code) == "d4p"]
    back, name = origin(request.GET.get("return"))
    return render(request, "library/track_split.html", {
        "track": track, "categories": categories, "back": back or reverse("library:track-detail", args=[pk]),
        "back_label": ORIGINS[name or "library:track-detail"], "origin": back})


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
