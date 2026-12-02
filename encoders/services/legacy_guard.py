"""Fail-closed guard against Liquidsoap scripts that still carry the retired
Legacy Aircheck recorder (2.1-A).

Until r0152 the main-air ``airtap`` script contained a continuously running
``output.file`` writing ``/run/isadoraair/aircheck-current.audio`` and a local
telnet control server (``settings.server.telnet`` plus ``server.register``).
The independent recorder (``aircheck/manual``) is now the only Aircheck system.
Anything that still contains the legacy recorder must never be written to the
script directory, persisted as a last-known-good (LKG), preflighted as a
candidate or launched, because it would resurrect an unbounded writer on tmpfs
with no maintenance timer left to cut it, and reopen a control listener.

This module is the single definition of "legacy-bearing".  It is deliberately
dependency free (no Django, no encoder manager) so every layer can use it
without an import cycle:

* ``encoder_manager._start_group`` -- the one choke point every launch path
  (accepted fast path, candidate, rejected-candidate fallback, rollback,
  reconciliation, generation substitution) passes through, before the script
  is written;
* ``lkg.read_lkg`` / ``lkg.write_lkg`` / ``lkg.write_candidate`` -- persisted
  state;
* ``preflight`` -- the static candidate pipeline, before a healthy child can be
  stopped.

Detection works on the *code* of the script: comments and the contents of string
literals are blanked first, so a destination name, mount, password or metadata
string that merely mentions "aircheck" (or any marker text) is never a false
positive.  Only the exact legacy output file path is also matched as a whole
string literal, because that path is data rather than syntax.  Findings are
reported as stable marker *names*, never as script lines: rendered scripts hold
destination credentials and must not be echoed.
"""
from __future__ import annotations

import re

# The legacy working-file path that output.file wrote.  The literal is kept
# here (and only here) so the retirement guard survives removal of the
# renderer constants.
LEGACY_AIRCHECK_CURRENT_PATH = "/run/isadoraair/aircheck-current.audio"
LEGACY_AIRCHECK_RUN_PREFIX = "/run/isadoraair/aircheck"

# name -> pattern, applied to the script with comments and string contents
# blanked out.
_CODE_MARKERS = {
    # The Aircheck recording branch.  The renderer emits no other file
    # output, so any ``output.file(`` is a recorder.
    "output.file": re.compile(r"\boutput\s*\.\s*file\s*\("),
    "aircheck_output": re.compile(r"\baircheck_output\b"),
    "aircheck_reopen_handler": re.compile(r"\baircheck_reopen_handler\b"),
    # The telnet control server, and its only consumer.
    "settings.server.telnet": re.compile(r"\bsettings\s*\.\s*server\s*\.\s*telnet\b"),
    "server.register": re.compile(r"\bserver\s*\.\s*register\s*\("),
    "server.telnet": re.compile(r"\bserver\s*\.\s*telnet\b"),
}

MARKER_NAMES = tuple(_CODE_MARKERS) + ("legacy_recording_path",)


class LegacyAircheckScriptError(ValueError):
    """Raised when a script containing the retired Legacy Aircheck recorder
    would be written, persisted or launched.  The message names markers only;
    it never contains script text."""

    def __init__(self, markers, context=""):
        self.markers = tuple(markers)
        where = f" ({context})" if context else ""
        super().__init__(
            "refusing to use a Liquidsoap script that still contains the retired "
            f"Legacy Aircheck recorder{where}; markers: {', '.join(self.markers)}"
        )


def _blank_strings_and_comments(text):
    """Return (code, literals).

    ``code`` is ``text`` with every comment and every string literal's
    contents replaced by spaces (length preserved), ``literals`` the decoded
    contents of each string literal.  Returns ``(None, None)`` when the text
    cannot be tokenized (an unterminated string), so the caller can fall back
    to the stricter raw scan.
    """
    out = []
    literals = []
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch == "#":
            # Comment to end of line (outside strings; ``#{...}`` interpolation
            # is only meaningful inside a string, handled below).
            while i < n and text[i] != "\n":
                out.append(" ")
                i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            out.append(quote)
            i += 1
            buf = []
            closed = False
            while i < n:
                c = text[i]
                if c == "\\" and i + 1 < n:
                    buf.append(text[i + 1])
                    out.append("  ")
                    i += 2
                    continue
                if c == quote:
                    closed = True
                    break
                buf.append(c)
                out.append("\n" if c == "\n" else " ")
                i += 1
            if not closed:
                return None, None
            out.append(quote)
            i += 1
            literals.append("".join(buf))
            continue
        out.append(ch)
        i += 1
    return "".join(out), literals


def find_legacy_aircheck_markers(script_text):
    """Names (never lines) of every legacy marker present.  Non-strings are
    treated as clean: the callers already reject non-text scripts."""
    if not isinstance(script_text, str):
        return []
    code, literals = _blank_strings_and_comments(script_text)
    found = []
    if code is None:
        # Cannot tokenize -> fail closed against the raw text, which can only
        # over-match.
        code = script_text
        literals = []
        raw_path = LEGACY_AIRCHECK_RUN_PREFIX in script_text
    else:
        raw_path = False
    for name, pattern in _CODE_MARKERS.items():
        if pattern.search(code):
            found.append(name)
    if raw_path or any(
        lit == LEGACY_AIRCHECK_CURRENT_PATH or lit.startswith(LEGACY_AIRCHECK_RUN_PREFIX)
        for lit in literals
    ):
        found.append("legacy_recording_path")
    return found


def script_contains_legacy_aircheck(script_text):
    return bool(find_legacy_aircheck_markers(script_text))


def assert_no_legacy_aircheck(script_text, *, context=""):
    markers = find_legacy_aircheck_markers(script_text)
    if markers:
        raise LegacyAircheckScriptError(markers, context)
