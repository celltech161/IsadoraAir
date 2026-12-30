"""Audio-gap captures on the Monitoring page. Every request is authorized here; the page only hides what it cannot use."""
import json
from functools import wraps

from django.http import FileResponse, JsonResponse
from django.views.decorators.http import require_GET, require_POST

from authz.evaluator import authorize, forbidden_response

from .models import emit_event
from .services import gap_captures

# The station's existing maintenance authority. A capture reads operational data and uses disk space, nothing more.
CAPABILITY = "monitoring.restart_service"


def _authorized(view):
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        result = authorize(request.user, CAPABILITY)
        if not result:
            return forbidden_response(result, user=request.user, capability_slug=CAPABILITY)
        try:
            return view(request, *args, **kwargs)
        except FileNotFoundError:
            return JsonResponse({"error": "This capture no longer exists."}, status=404)
    return wrapper


def _body(request):
    try:
        value = json.loads(request.body or b"{}")
    except (ValueError, UnicodeDecodeError):
        value = None
    return value if isinstance(value, dict) else None


def _public(capture):
    fields = ("id", "kind", "reason", "requested_at", "state", "collect_until", "finished_at", "source", "notes", "unavailable", "bytes")
    history = capture.get("history") or {}
    return {**{name: capture.get(name) for name in fields}, "source_label": gap_captures.SOURCES.get(capture.get("source"), ""),
            "presses": [press["at"] for press in capture.get("presses", ())],
            "history_from": history.get("from"), "history_to": history.get("covered_until") or history.get("to")}


def _audit(request, action, ids):
    emit_event(category="monitoring", level="info", title=f"Audio-gap capture {action}",
               detail={"captures": ids[:20], "user": request.user.get_username()})


@require_GET
def status(request):
    """Polled with the page. An account without the capability learns only that there is nothing to show."""
    if not authorize(request.user, CAPABILITY):
        return JsonResponse({"visible": False, "captures": []})
    state, message, history = gap_captures.availability()
    captures = [_public(capture) for capture in gap_captures.listing()]
    return JsonResponse({
        "visible": state != "hidden", "ready": state == "ready", "message": message,
        "history_seconds": history["history_s"] if history and state == "ready" else None,
        "encoders": gap_captures.encoder_state() if state == "ready" else None, "collect_seconds": gap_captures.AFTER_S,
        "captures": captures, "storage_bytes": gap_captures.stored_bytes(),
    })


@require_POST
@_authorized
def capture(request):
    try:
        value, created = gap_captures.start()
    except gap_captures.CaptureRefused as exc:
        return JsonResponse({"error": str(exc)}, status=409)
    if created:
        _audit(request, "started", [value["id"]])
    return JsonResponse({"capture": _public({**value, "bytes": None}), "created": created}, status=202)


@require_GET
@_authorized
def detail(request, capture_id):
    value = gap_captures.load(capture_id)
    try:
        summary = (gap_captures.CAPTURES_DIR / capture_id / "summary.txt").read_text(encoding="utf-8")[:60000]
    except OSError:
        summary = ""
    return JsonResponse({"capture": _public(value), "summary": summary, "files": value.get("files", [])})


@require_POST
@_authorized
def annotate(request, capture_id):
    body = _body(request)
    if body is None or not all(isinstance(body.get(name), (str, type(None))) for name in ("source", "notes")):
        return JsonResponse({"error": "Invalid request."}, status=400)
    try:
        gap_captures.annotate(capture_id, source=body.get("source"), notes=body.get("notes"))
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    return JsonResponse({"capture": _public(gap_captures.load(capture_id))})


@require_GET
@_authorized
def download(request, capture_id):
    try:
        content = gap_captures.package(capture_id)
    except BlockingIOError:
        return JsonResponse({"error": "This capture is still collecting. Try again in a minute."}, status=409)
    except gap_captures.CaptureRefused as exc:
        return JsonResponse({"error": str(exc)}, status=409)
    return FileResponse(content, as_attachment=True, filename=f"audio-gap-{capture_id}.zip", content_type="application/zip",
                        headers={"Cache-Control": "no-store"})


@require_POST
@_authorized
def delete(request):
    body = _body(request)
    ids = body.get("ids") if body is not None else None
    if not isinstance(ids, list) or not 0 < len(ids) <= gap_captures.MAX_CAPTURES or not all(isinstance(i, str) for i in ids):
        return JsonResponse({"error": "Invalid request."}, status=400)
    deleted, busy = gap_captures.delete(ids)
    if deleted:
        _audit(request, "deleted", deleted)
    return JsonResponse({"deleted": deleted, "busy": busy})
