"""The TuneIn AIR endpoint policy (roadmap 3.17).

The endpoint is operator-editable, but the request carries the partner ID and key in its query string, so it
may only go to a host this code names, over HTTPS, at the AIR submission path. Checked at the model/Admin
boundary and again immediately before every request. Nothing here echoes the value it rejects: a mistyped
URL can contain the credentials themselves."""
from urllib.parse import urlsplit

from django.core.exceptions import ValidationError

DEFAULT_URL = "https://air.radiotime.com/Playing.ashx"
# Adding a host is a reviewed code change: a host that merely answers is not known to be the same service.
ALLOWED_HOSTS = ("air.radiotime.com",)
PATH = "/Playing.ashx"


def problem(url) -> str:
    """Why ``url`` may not be used, or "" when it may."""
    if not isinstance(url, str) or not url:
        return "no endpoint is configured"
    if any(c.isspace() or not c.isprintable() for c in url) or "\\" in url:
        return "the endpoint contains spaces, control characters or backslashes"
    if "?" in url or "#" in url:
        return "the endpoint must not contain a query string or fragment"
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return "the endpoint is not a valid URL"
    if parts.scheme != "https":
        return "the endpoint must start with https://"
    if "@" in parts.netloc:
        return "the endpoint must not contain a user name or password"
    host = parts.hostname or ""
    if host not in ALLOWED_HOSTS or port not in (None, 443) or parts.netloc.lower() not in (host, f"{host}:443"):
        return f"the endpoint host must be {' or '.join(ALLOWED_HOSTS)} on the standard HTTPS port"
    if parts.path != PATH:
        return f"the endpoint path must be {PATH}"
    return ""


def validate(url):
    reason = problem(url)
    if reason:
        raise ValidationError(reason[0].upper() + reason[1:] + ".")
