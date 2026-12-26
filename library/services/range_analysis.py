"""D4-P for a file that the strict decoder refuses, although its audio is intact (roadmap 2.29 R10-B, docs/RANGE_ANALYSIS.md).

``after_refusal`` is called when D4-P has refused a file's contents. The read-only inspector (``media_integrity``) looks at
the file's structure, and D4-P analyzes exactly the audio's own bytes, strictly, from the same open file. The inspector's
rules decide what that is worth: every other byte must be accounted for, and nothing may suggest missing audio.

One defect of the audio itself is let through (r0187): an MP3 whose last frame is incomplete, if that is all that is wrong
(``media_integrity``'s ``terminal_frame``). All frames in front of it are analyzed. Its result has its own method and identity,
the finding stays, and the recording stays unproven: its real end may be missing.

Otherwise the result is ``strict_audio_range``. That is not a strictly verified file: its identity has another algorithm, so nothing
that asks for a strict identity accepts it, and nothing here decides whether the file may be aired.

The background analysis worker uses this, and recurring deliveries under their own policy (``deliveries``). All other
publishers and imports stay strict (R10-C)."""
from __future__ import annotations

import re
from dataclasses import dataclass

from library.services import audio_identity, media_integrity as integrity, stereo_analysis

ACCEPTED = (integrity.COMPLETE, integrity.NO_LOSS_FOUND)


@dataclass
class Fallback:
    """``result`` and ``verification`` together, or neither. ``report`` is the inspector's, if it reached an answer: the
    same one an integrity check would give."""
    code: str = ""                               # why there is no analysis (library.services.analysis_jobs)
    reason: str = ""
    result: stereo_analysis.Result | None = None
    verification: dict | None = None             # stored in the waveform cache; waveform_cache.range_problem checks it
    report: integrity.Report | None = None


def after_refusal(refused, path, witness, rate, window_seconds, target, *, timeout) -> Fallback:
    """``refused``: the ``AnalysisFailed`` of the ordinary analysis of the file with this ``witness``."""
    reason = re.sub(r" @ 0x[0-9a-f]+", "", str(refused))
    if timeout <= 0:
        return Fallback("time_limit", f"no time was left to look at the file ({reason})")
    measured, stopped = [], []

    def measure(fd, seen, source, fds, seconds):
        try:
            result = stereo_analysis.analyze_range(fd, path, seen, source, fds, rate, window_seconds, target, timeout=seconds)
        except stereo_analysis.AnalysisFailed as exc:
            if exc.code == "time_limit":
                raise TimeoutError from None
            if exc.refuses_file:
                return None, str(exc)
            stopped.append(exc)                  # no answer about the audio: the host, or only the waveform
            raise integrity.ToolFailure(str(exc)) from None
        measured.append(result)
        return result.identity, ""

    report = integrity.inspect(path, timeout=timeout, witness=witness, refusal=reason if refused.refuses_file else None,
                               measure=measure)
    if report.status != integrity.INSPECTED:
        code = {integrity.SOURCE_CHANGED: "source_changed", integrity.TIME_LIMIT: "time_limit"}.get(report.status)
        if code is None:
            code = "operational"
            if stopped:
                code = "waveform_failed" if stopped[0].code in stereo_analysis.CONTENT_CODES else stopped[0].code
        return Fallback(code, f"{report.reason or 'the file could not be inspected'} ({reason})")
    if report.strict["verified"]:
        return Fallback("waveform_failed", reason, report=report)
    algorithm, verification = evidence_of(report)
    if algorithm is None or not measured:
        return Fallback(refused.code, reason, report=report)
    result = measured[0]
    result.identity = {**result.identity, "algorithm": algorithm}
    return Fallback(result=result, report=report, verification=verification)


def evidence_of(report) -> tuple[str | None, dict | None]:
    """``(identity algorithm, verification to store)`` for the audio range of an inspected file, or two times None."""
    if report.method == integrity.STRICT_RANGE and report.completeness in ACCEPTED:
        algorithm, method, more = audio_identity.RANGE_ALGORITHM, report.method, {}
    elif only_the_last_frame(report):
        algorithm, method = audio_identity.CUT_ALGORITHM, integrity.STRICT_RANGE_CUT
        more = {"last_frame": {name: report.terminal_frame[name] for name in ("offset", "present_bytes", "expected_bytes")}}
    else:
        return None, None
    return algorithm, {"method": method, "completeness": report.completeness, "inspector": integrity.INSPECTOR,
                       "findings": sorted(report.codes), "range": dict(report.audio_range), **more}


def only_the_last_frame(report) -> bool:
    """Every byte is accounted for, all whole frames decode strictly, and the range ends exactly where the cut one begins."""
    frame = report.terminal_frame
    return bool(frame and frame["isolated"] and report.kind == "mpeg" and not report.strict["verified"] and report.range_decodes
                and report.audio_range and report.audio_range["end"] == frame["offset"])
