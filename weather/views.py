import json

from django.contrib.auth.decorators import login_not_required
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from weather import services


@login_not_required
@csrf_exempt
@require_http_methods(["POST"])
def api_gw3000_ingest(request):
    """The local GW3000/Ecowitt gateway's report. (login_not_required)
    because the gateway cannot log in; who may report is decided by
    services.check_gateway_request() instead. Ecowitt gateways POST
    form-encoded fields by default, so form data is checked first; JSON is
    accepted too in case that's ever reconfigured."""
    try:
        size = int(request.META.get("CONTENT_LENGTH") or 0)
    except ValueError:
        size = services.MAX_REPORT_BYTES + 1
    if size > services.MAX_REPORT_BYTES:
        return JsonResponse({"error": "Report too large"}, status=413)
    if request.content_type == "application/json":
        try:
            payload = json.loads(request.body)
        except ValueError:
            payload = None
    else:
        payload = request.POST.dict()

    if not isinstance(payload, dict) or not 0 < len(payload) <= services.MAX_REPORT_FIELDS:
        return JsonResponse({"error": "Bad Request"}, status=400)

    try:
        services.check_gateway_request(payload, _client_address(request))
    except services.GatewayRefused as refused:
        services.note_refusal(refused.reason)
        return JsonResponse({"error": "Forbidden"}, status=403)

    services.record_gateway_payload(payload)
    services.smooth_wind()
    return JsonResponse({"ok": True})


def _client_address(request):
    """The sender. nginx is the only client that connects from this computer, and it sets X-Real-IP itself, replacing
    whatever the sender put there; from any other peer the header proves nothing and is ignored."""
    peer = request.META.get("REMOTE_ADDR", "")
    return request.headers.get("X-Real-IP", peer) if peer in ("127.0.0.1", "::1", "") else peer
