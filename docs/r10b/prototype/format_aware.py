"""PROTOTYPE (R10-B, not used by the application): strict-first D4-P, then D4-P over the audio's own bytes.

``analyze`` runs the released D4-P first. Only if that refuses the *content* does the accepted inspector
(``media_integrity.inspect``) look at the file. Its strict decode of the audio range is done by D4-P itself: the same
released ``stereo_analysis.analyze``, with the range in place of the file in every ffprobe and ffmpeg command. So the probe,
the identity, the waveform, the envelope and the Cue Out table come from one source, the range is decoded once (as D4-P
always does), and the inspector's rules decide afterwards what that decode is worth.

The two hooks below replace module attributes and are therefore for one thread only. The production form is a keyword
argument in each place; see README.md."""
from __future__ import annotations

import contextlib
import subprocess
import threading
import time
import types
from dataclasses import asdict, dataclass, field

from library.services import audio_identity, media_integrity as mi, stereo_analysis as sa

#: Raise when the same bytes could get another answer. Stored with every answer.
INSPECTOR = "range/1"
#: An identity of a range names itself so. Every release so far treats an unknown algorithm as "not verified": such a
#: cache is shown, but feeds no Repick, no approval and no Cue Out on air.
RANGE_ALGORITHM = "isadoraair-audio-range/v1:pcm_s32le:2ch:native-rate:sha256"

STRICT_FILE, STRICT_RANGE, DAMAGED, UNPROVEN, OPERATIONAL = (
    "strict_file", "strict_audio_range", "incomplete_or_damaged", "unproven", "operational_failure")
#: D4-P's refusals that are about the bytes. Everything else is never followed by an inspection.
CONTENT = {"undecodable", "unreadable", "no_audio"}


@dataclass
class Verification:
    """Independent answers. None of them is derived from another by a reader; ``outcome`` names the case for a job."""
    outcome: str
    whole_file: str                             # "passed", "refused" or "unanswered": the released D4-P on the file itself
    whole_file_reason: str = ""
    method: str = mi.NO_METHOD                  # strict_file, strict_audio_range or none
    completeness: str = mi.NOT_ASSESSED         # after a passed whole file: not looked at, NOT "complete"
    findings: list = field(default_factory=list)
    audio_range: dict | None = None             # {"offset", "end"}: only with strict_audio_range
    code: str = ""                              # analysis_jobs' code, if there is no analysis
    reason: str = ""
    witness: dict | None = None
    decoder: str = ""
    inspector: str = INSPECTOR
    report: object = field(default=None, repr=False)     # the inspector's Report: what the integrity check stores today

    @property
    def warning_candidate(self) -> bool:
        """Evidence for R10-C, not an admission: every byte is accounted for and nothing suggests missing audio."""
        return self.outcome == STRICT_RANGE and self.completeness in (mi.COMPLETE, mi.NO_LOSS_FOUND)

    def as_dict(self):
        return {k: v for k, v in asdict(self).items() if k != "report"}


class Counted:
    """Programs started, for the performance figures."""
    def __init__(self):
        self.programs = []


@contextlib.contextmanager
def _tools(source=None, fds=(), counted=None):
    """``stereo_analysis`` and ``audio_identity`` start their programs through this. With ``source``, the one input
    argument naming the open file is replaced by it, and its descriptors are handed on."""
    def prepared(cmd, kwargs):
        if counted is not None:
            counted.programs.append(cmd[0])
        if source is not None:
            places = [i for i, part in enumerate(cmd) if str(part).startswith("/proc/self/fd/")]
            if len(places) != 1:
                raise AssertionError(f"one input expected: {cmd}")
            cmd = [*cmd[:places[0]], source, *cmd[places[0] + 1:]]
            kwargs = {**kwargs, "pass_fds": tuple({*kwargs.get("pass_fds", ()), *fds})}
        return cmd, kwargs

    def run(cmd, **kwargs):
        cmd, kwargs = prepared(cmd, kwargs)
        return saved[0].run(cmd, **kwargs)

    def popen(cmd, **kwargs):
        cmd, kwargs = prepared(cmd, kwargs)
        return saved[0].Popen(cmd, **kwargs)
    shim = types.SimpleNamespace(**{name: getattr(subprocess, name) for name in (
        "PIPE", "DEVNULL", "SubprocessError", "TimeoutExpired", "CalledProcessError")}, run=run, Popen=popen)
    saved = sa.subprocess, audio_identity.subprocess
    sa.subprocess = audio_identity.subprocess = shim
    try:
        yield
    finally:
        sa.subprocess, audio_identity.subprocess = saved


class _AnalysisStopped(Exception):
    def __init__(self, error):
        self.error = error


def _inspect(path, refusal, measure, timeout):
    """The released inspector with its two strict decodes answered: the file's by the refusal D4-P already has, the
    range's by D4-P. Everything else, and every rule, is the inspector's."""
    calls = []

    def strict(source, fds, seconds):
        calls.append(source)
        if len(calls) == 1:
            return None, refusal
        return measure(source, fds, seconds)
    released, owner = mi._strict, threading.get_ident()
    mi._strict = lambda *args: strict(*args) if threading.get_ident() == owner else released(*args)
    try:
        return mi.inspect(path, timeout=timeout)
    finally:
        mi._strict = released


def analyze(path, witness, rate, window_seconds, target, *, timeout=audio_identity.DEFAULT_TIMEOUT_SECONDS, counted=None):
    """``(stereo_analysis.Result or None, Verification)``. Never raises for the file's sake."""
    deadline = time.monotonic() + timeout
    base = dict(witness=witness, decoder=audio_identity.decoder_version())
    try:
        with _tools(counted=counted):
            result = sa.analyze(path, witness, rate, window_seconds, target, timeout=timeout)
        return result, Verification(STRICT_FILE, "passed", method=mi.STRICT_FILE, **base)
    except sa.AnalysisFailed as exc:
        refusal, code = str(exc), exc.code
    if code not in CONTENT:
        return None, Verification(OPERATIONAL, "unanswered", refusal, code=code, reason=refusal, **base)

    measured = []

    def measure(source, fds, seconds):
        try:
            with _tools(source, fds, counted):
                measured.append(sa.analyze(path, witness, rate, window_seconds, target, timeout=seconds))
        except sa.AnalysisFailed as exc:
            if exc.code == "time_limit":
                raise TimeoutError from None
            if exc.code not in CONTENT:
                raise _AnalysisStopped(exc) from None        # not an answer about the bytes
            return None, str(exc)
        return measured[0].identity, ""

    stopped = []

    def guarded(*args):
        try:
            return measure(*args)
        except _AnalysisStopped as exc:
            stopped.append(exc.error)
            raise mi._ToolFailure(str(exc.error)) from None
    left = deadline - time.monotonic()
    if left <= 0:
        return None, Verification(OPERATIONAL, "refused", refusal, code="time_limit", reason="no time left", **base)
    report = _inspect(path, refusal, guarded, left)
    if report.status != mi.INSPECTED:
        code = {mi.SOURCE_CHANGED: "source_changed", mi.TIME_LIMIT: "time_limit"}.get(
            report.status, stopped[0].code if stopped else "operational")
        return None, Verification(OPERATIONAL, "refused", refusal, code=code, reason=report.reason, report=report, **base)
    if not audio_identity.same_witness(witness, report.witness):
        return None, Verification(OPERATIONAL, "refused", refusal, code="source_changed", report=report,
                                  reason="the file changed before the inspection", **base)
    answers = dict(whole_file="refused", whole_file_reason=refusal, completeness=report.completeness,
                   findings=[f["code"] for f in report.findings], report=report, **base)
    if report.method == mi.STRICT_RANGE and measured:
        facts, result = report.facts, measured[0]
        begin, end = ((facts["first_frame"], facts["frames_end"]) if report.kind == "mpeg" else
                      (facts["frames_start"], next((r["offset"] for r in report.regions if r["offset"] >= facts["frames_start"]),
                                                   witness["size"])))
        result.identity = {**result.identity, "algorithm": RANGE_ALGORITHM}
        return result, Verification(STRICT_RANGE, method=mi.STRICT_RANGE, audio_range={"offset": begin, "end": end}, **answers)
    outcome = DAMAGED if report.completeness == mi.INCOMPLETE else UNPROVEN
    return None, Verification(outcome, code=code, reason=refusal, **answers)
