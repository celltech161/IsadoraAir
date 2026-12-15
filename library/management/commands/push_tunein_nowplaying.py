"""Push the currently-playing track to TuneIn's AIR API when it changes.

TuneIn's rule (per their docs at https://tunein.com/broadcasters/api/)
is exactly one HTTP call per song change -- they warn against timer-
based repeated submission. This command reconciles the two by running
on a fast timer (every ~30s) but only issuing an outbound request
when the current PlayEvent's id differs from what we last pushed:

  running latest = PlayEvent.objects.order_by('-started_at').first()
  if running_latest.id == config.last_pushed_play_event_id:
      no-op
  else:
      GET <config.api_url>?<credentials>&title=...&artist=...
      update config.last_pushed_play_event_id on 200

That way TuneIn sees one call per track change no matter how often the
timer fires. commercial=true is set when the PlayEvent's category_kind
is 'Spot', matching TuneIn's semantics for a non-music air block.

Config carries station_id / partner_id / partner_key + an enabled
flag. Disabled or missing config = silent no-op; a fresh install
running this timer does no harm until the operator fills the form in
at /admin/library/tuneinconfig/.

The request carries the credentials in its query string (TuneIn's API), so it goes only to an HTTPS
endpoint library.services.tunein_endpoint accepts, redirects are never followed, and what is recorded
about a failure is one of this module's fixed descriptions: never an exception message, a URL or any
part of TuneIn's response, any of which can repeat the credentials.
"""
import contextlib
import logging

from django.core.management.base import BaseCommand
from django.utils import timezone

import requests

from library.services import tunein_endpoint

def _describe_response(code) -> tuple[bool, str]:
    if 200 <= code < 300:
        return True, f"HTTP {code}"
    if 300 <= code < 400:
        kind = "redirect not followed"
    elif code in (401, 403):
        kind = "authentication refused"
    elif code == 429:
        kind = "rate limited"
    else:
        kind = "rejected" if code < 500 else "server error"
    return False, f"HTTP {code} ({kind})"


# The one status text for a response whose code is not a real HTTP status.
UNEXPECTED_STATUS = "unexpected HTTP status"
TLS_FAILED = "TLS verification or handshake failed"
TIMED_OUT = "timed out"
CONNECTION_FAILED = "connection failed"
REQUEST_FAILED = "request failed"                 # no exception name, text or detail: those can echo the URL
_REJECTED = "endpoint rejected: "


def _describe_error(exc) -> str:
    """A class of failure only: exception text carries the prepared URL, and so can its class name."""
    if isinstance(exc, requests.exceptions.SSLError):
        return TLS_FAILED
    if isinstance(exc, requests.exceptions.Timeout):
        return TIMED_OUT
    if isinstance(exc, requests.exceptions.ConnectionError):
        return CONNECTION_FAILED
    return REQUEST_FAILED


def _closed_statuses() -> frozenset:
    """Every status text this module can write, as the complete set: nothing else is ever displayed."""
    texts = set()
    for code in range(100, 600):                  # ASCII digits by construction
        ok, msg = _describe_response(code)
        texts.add(f"{'OK' if ok else 'FAIL'}: {msg}")
    for msg in (UNEXPECTED_STATUS, TLS_FAILED, TIMED_OUT, CONNECTION_FAILED, REQUEST_FAILED):
        texts.add(f"FAIL: {msg}")
    for reason in tunein_endpoint.REASONS:
        texts.add(f"FAIL: {_REJECTED}{reason}")
    return frozenset(texts)


_CLOSED_STATUSES = _closed_statuses()


def safe_status(value) -> str:
    """``value`` only when it is exactly one of the texts this release can write, "" for a blank one, and a
    fixed notice for everything else, including any text recorded by an earlier version."""
    if not value:
        return ""
    if value in _CLOSED_STATUSES:
        return value
    return ("Hidden: recorded by an earlier version, and it may contain credentials. "
            "The next submission replaces it.")


def describe_status_code(code) -> tuple[bool, str]:
    """``_describe_response`` for a status a response can really have; anything else is one fixed text."""
    if isinstance(code, int) and not isinstance(code, bool) and 100 <= code <= 599:
        return _describe_response(code)
    return False, UNEXPECTED_STATUS


@contextlib.contextmanager
def _quiet_http_logging():
    """urllib3 can log the request line, query string included; nothing it says here may reach a log."""
    loggers = [logging.getLogger(name) for name in ("urllib3", "urllib3.connectionpool", "urllib3.connection",
                                                    "urllib3.response", "urllib3.poolmanager")]
    previous = [logger.disabled for logger in loggers]
    for logger in loggers:
        logger.disabled = True
    try:
        yield
    finally:
        for logger, disabled in zip(loggers, previous):
            logger.disabled = disabled


class Command(BaseCommand):
    help = "Push the current PlayEvent to TuneIn AIR when it changes (dedupe-by-id)."

    def add_arguments(self, parser):
        parser.add_argument("--timeout", type=float, default=8.0,
                             help="HTTP timeout (default 8s).")
        parser.add_argument("--force", action="store_true",
                             help="Push even if the latest PlayEvent id matches last_pushed_play_event_id.")

    def handle(self, *args, **opts):
        from library.models import CategoryKind, PlayEvent, TuneInConfig

        cfg = TuneInConfig.load()
        if not cfg.enabled:
            return
        if not (cfg.station_id and cfg.partner_id and cfg.partner_key):
            self.stderr.write("TuneIn config incomplete -- fill in Admin > Config > TuneIn AIR.")
            return

        latest = PlayEvent.objects.order_by("-started_at").first()
        if latest is None:
            return  # nothing has aired yet

        if not opts["force"] and latest.id == cfg.last_pushed_play_event_id:
            return  # already told TuneIn about this one

        # Per-CategoryKind opt-in: only push kinds explicitly enabled at
        # /admin/library/categorykind/. Do NOT bump
        # last_pushed_play_event_id on skip -- when the next
        # push-enabled kind airs, we still detect it as new. Compare
        # case-insensitively because PlayEvent.category_kind is a
        # snapshot of the human-facing name (e.g. "Mix Show") while
        # CategoryKind.code is a lower-case slug ("mixshow"); the code
        # is what we filter on. We resolve the code by name for
        # robustness, then check its enabled flag.
        kind_snapshot = (latest.category_kind or "").strip()
        if kind_snapshot:
            kind_row = CategoryKind.objects.filter(name__iexact=kind_snapshot).only(
                "send_to_tunein_air", "code"
            ).first()
            if kind_row is not None and not kind_row.send_to_tunein_air:
                return  # kind exists but is opted out -- silent no-op
            if kind_row is None:
                # A snapshot that no longer matches any live kind (kind was
                # renamed since this PlayEvent was recorded). Play it safe
                # and skip -- opting into an unknown kind shouldn't be
                # automatic.
                return

        # Blank title = nothing worth reporting (unusual, but engine
        # instrumentation could produce it during an odd deck fail).
        title = (latest.track_title or "").strip()
        if not title:
            return

        artist = (latest.track_artist or "").strip()
        album = (latest.album_title or "").strip()
        is_commercial = (latest.category_kind or "").lower() == "spot"

        params = {
            "partnerId": cfg.partner_id,
            "partnerKey": cfg.partner_key,
            "id": cfg.station_id,
            "title": title,
            "artist": artist,
        }
        if album:
            params["album"] = album
        if is_commercial:
            params["commercial"] = "true"

        # Checked again here, not only in Admin: the row can be written without validation. A NULL column (a
        # row written before the column existed) resolves to the secure default, which is checked the same way.
        url = cfg.effective_api_url
        rejected = tunein_endpoint.problem(url)
        if rejected:
            self._record_result(cfg, latest, ok=False, msg=f"{_REJECTED}{rejected}")
            return

        try:
            with _quiet_http_logging():
                resp = requests.get(url, params=params, timeout=opts["timeout"], allow_redirects=False,
                                    verify=True)
        except Exception as exc:                  # any traceback here would print the prepared URL
            self._record_result(cfg, latest, ok=False, msg=_describe_error(exc))
            return

        # TuneIn's status code is the authoritative signal per their docs; the body is never read into
        # diagnostics.
        ok, msg = describe_status_code(resp.status_code)
        self._record_result(cfg, latest, ok=ok, msg=msg)

    def _record_result(self, cfg, play_event, ok, msg):
        """Persist push outcome onto TuneInConfig. Only bumps
        last_pushed_play_event_id on success -- a failed push leaves
        the dedupe pointer alone so the NEXT timer fire re-tries the
        same PlayEvent (TuneIn's rate limiter permitting)."""
        cfg.last_pushed_at = timezone.now()
        cfg.last_push_status = f"{'OK' if ok else 'FAIL'}: {msg}"
        fields = ["last_pushed_at", "last_push_status"]
        if ok:
            cfg.last_pushed_play_event_id = play_event.id
            fields.append("last_pushed_play_event_id")
        # save with update_fields so a concurrent admin edit on other
        # config fields (station_id etc) can't race with this write.
        cfg.save(update_fields=fields)
        if not ok:
            self.stderr.write(f"TuneIn push failed for PlayEvent {play_event.id}: {msg}")
