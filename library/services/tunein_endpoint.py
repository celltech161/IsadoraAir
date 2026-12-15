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

# Every reason problem() can give, fixed text only: these are what a stored status may repeat, so none of them
# may contain any part of the value that was rejected.
NOT_CONFIGURED = "no endpoint is configured"
BAD_CHARACTERS = "the endpoint contains spaces, control characters or backslashes"
QUERY_OR_FRAGMENT = "the endpoint must not contain a query string or fragment"
NOT_A_URL = "the endpoint is not a valid URL"
NOT_HTTPS = "the endpoint must start with https://"
USER_INFO = "the endpoint must not contain a user name or password"
WRONG_HOST = f"the endpoint host must be {' or '.join(ALLOWED_HOSTS)} on the standard HTTPS port"
WRONG_PATH = f"the endpoint path must be {PATH}"
REASONS = frozenset({NOT_CONFIGURED, BAD_CHARACTERS, QUERY_OR_FRAGMENT, NOT_A_URL, NOT_HTTPS, USER_INFO,
                     WRONG_HOST, WRONG_PATH})


def resolve(stored):
    """The endpoint to use for a stored value: the secure default for a database NULL (a row written before
    the column existed), the stored text otherwise. Anything else, including "", is left for problem() to
    refuse; a malformed or unauthorized value is never read as a request for the default."""
    return DEFAULT_URL if stored is None else stored


def problem(url) -> str:
    """Why ``url`` may not be used, or "" when it may."""
    if not isinstance(url, str) or not url:
        return NOT_CONFIGURED
    if any(c.isspace() or not c.isprintable() for c in url) or "\\" in url:
        return BAD_CHARACTERS
    if "?" in url or "#" in url:
        return QUERY_OR_FRAGMENT
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return NOT_A_URL
    if parts.scheme != "https":
        return NOT_HTTPS
    if "@" in parts.netloc:
        return USER_INFO
    host = parts.hostname or ""
    if host not in ALLOWED_HOSTS or port not in (None, 443) or parts.netloc.lower() not in (host, f"{host}:443"):
        return WRONG_HOST
    if parts.path != PATH:
        return WRONG_PATH
    return ""


def validate(url):
    reason = problem(url)
    if reason:
        raise ValidationError(reason[0].upper() + reason[1:] + ".")
