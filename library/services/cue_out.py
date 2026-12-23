"""Automatic Cue Out: where the final silence of a Track's audio begins (docs/CUE_OUT.md).

``TailScan`` watches the native-rate PCM that D4-P already decodes for the strict audio identity (interleaved stereo,
signed 32-bit). For digital silence and for each whole dBFS level from -60 to -110 it keeps the position after the last frame
in which either channel's sample exceeds that level. That small table is stored in the waveform cache, so a changed setting
needs no new decode. Later sound always replaces an earlier answer, so a pause inside the audio can never be one.

A Cue Out is metadata: nothing in playout reads it yet. ``library.services.cue_markers`` decides whether a proposal may be
written. This module imports no other part of the application: a service that an update has not restarted may load it beside
older modules."""
from __future__ import annotations

import logging
import math

logger = logging.getLogger(__name__)

#: Part of every stored table and of the analysis jobs' settings. Raise it when the same audio could give other positions.
VERSION = 1
MARKER = "cue_out_seconds"
OFF, DIGITAL, THRESHOLD = "off", "digital", "threshold"
LOUDEST_DB, QUIETEST_DB = -60, -110
LEVELS = tuple(range(QUIETEST_DB, LOUDEST_DB + 1))
HOLD_SECONDS = 0.05                      # kept after the last sound
MINIMUM_SECONDS = 0.5                    # a shorter tail is not worth a Cue Out

FRAME_BYTES = 8
STEP_FRAMES = 4096
#: ffmpeg's "-ac 2" writes a mono source to both channels 3.01 dB lower than it is, and than it is played.
MONO_GAIN = math.sqrt(0.5)


# ------------------------------------------------------------------ detection

class TailScan:
    """Each chunk only gets a peak measurement. It supersedes every earlier chunk that reaches no higher level, so the
    chunks kept reach ever fewer levels (at most one chunk per level, usually one or two), whatever the recording. Exact
    positions are looked for once, at the end, from the back of those chunks."""

    def __init__(self, rate, source_channels=2, audio_streams=1):
        import numpy
        self.numpy, self.rate, self.channels = numpy, rate, source_channels
        self.unsupported = ("audio streams" if audio_streams != 1 else
                            "channels" if source_channels not in (1, 2) else "")
        gain = MONO_GAIN if source_channels == 1 else 1.0
        # Ascending: digital silence, then -110 ... -60 dBFS.
        self.limits = numpy.array([0, *(int(10 ** (db / 20) * gain * 2 ** 31) for db in LEVELS)], numpy.int64)
        self.last = [0] * len(self.limits)     # frames up to and including the last one above the limit
        self.frames = 0
        self.rest = b""
        self.pending = []                      # (first frame, samples, number of limits its peak exceeds), falling
        self.failed = False

    def add(self, chunk):
        """Never raises: a fault here costs the Cue Out, not the analysis or a publication."""
        if self.unsupported or self.failed:
            return
        try:
            self._add(chunk)
        except Exception:
            self._fail()

    def _fail(self):
        self.failed = True
        self.pending.clear()
        logger.exception("the Cue Out tail scan failed; the analysis continues without it")

    def _add(self, chunk):
        if self.rest:
            chunk = self.rest + bytes(chunk)
        whole = len(chunk) // FRAME_BYTES
        self.rest = bytes(chunk[whole * FRAME_BYTES:])
        if not whole:
            return
        samples = self.numpy.frombuffer(bytes(chunk), "<i4", whole * 2)     # an own copy: the buffer may be reused
        peak = max(int(samples.max()), -int(samples.min()))
        reach = int(self.numpy.searchsorted(self.limits, peak, side="left"))
        if reach:
            while self.pending and self.pending[-1][2] <= reach:
                self.pending.pop()
            self.pending.append((self.frames, samples.reshape(whole, 2), reach))
        self.frames += whole

    def _settle(self):
        found = 0
        while self.pending:                                    # the latest first: it settles the lowest limits
            first, samples, reach = self.pending.pop()
            self._scan(first, samples, found, reach)
            found = reach

    def _scan(self, first, samples, found, reachable):
        np = self.numpy
        end = len(samples)
        while found < reachable:
            start = max(0, end - STEP_FRAMES)
            block = samples[start:end]
            high = np.maximum(block.max(axis=1).astype(np.int64), -block.min(axis=1).astype(np.int64))
            above = np.maximum.accumulate(high[::-1])          # loudest sample from here to the end of the block
            for place in np.searchsorted(above, self.limits[found:reachable], side="right").tolist():
                if place == len(above):
                    break                                      # and so for every higher limit in this block
                self.last[found] = first + end - place
                found += 1
            end = start

    def table(self, identity) -> dict | None:
        """The stored form, bound to the decoded audio it was measured on; None if nothing reliable was measured."""
        base = {"version": VERSION, "audio_sha256": identity["sha256"], "source_channels": self.channels}
        if self.unsupported:
            return {**base, "unsupported": self.unsupported}
        if self.failed:
            return None
        try:
            self._settle()
        except Exception:
            self._fail()
            return None
        if self.rest or self.frames != identity["frames"]:
            logger.error("the Cue Out tail scan saw %s of %s frames; not used", self.frames, identity["frames"])
            return None
        return {**base, "last_frames": list(self.last)}


def usable(table, identity) -> bool:
    """A table of this detector version, measured on exactly this decoded audio."""
    if not isinstance(table, dict) or not isinstance(identity, dict) or table.get("version") != VERSION \
            or not identity.get("sha256") or table.get("audio_sha256") != identity["sha256"]:
        return False
    if table.get("unsupported"):
        return True
    frames = table.get("last_frames")
    return (isinstance(frames, list) and len(frames) == len(LEVELS) + 1
            and all(type(n) is int and 0 <= n <= identity["frames"] for n in frames)
            and all(a >= b for a, b in zip(frames, frames[1:])))


def propose(table, identity, mode, threshold_db=None) -> float | None:
    """The Cue Out for this audio, or None: play to the end of the file. Needs a ``usable`` table.

    A fractional threshold uses the next quieter whole level. Audio with nothing above the threshold gets none: that is a
    fault to look at, not a tail."""
    if mode not in (DIGITAL, THRESHOLD) or table.get("unsupported"):
        return None
    index = 0
    if mode == THRESHOLD:
        index = 1 + min(LOUDEST_DB, max(QUIETEST_DB, math.floor(threshold_db))) - QUIETEST_DB
    last, rate = table["last_frames"][index], identity["sample_rate"]
    if not last:
        return None
    value = math.ceil((last / rate + HOLD_SECONDS) * 1000 - 1e-6) / 1000        # whole milliseconds, never earlier
    return value if identity["frames"] / rate - value >= MINIMUM_SECONDS else None


# ------------------------------------------------------------------ settings

def settings_for(category, config=None) -> tuple:
    """``(mode, threshold)`` for a Track of this category. Mode and threshold are inherited independently; the threshold is
    None unless the mode uses it. (getattr: the models of a service not yet restarted lack these fields.)"""
    if config is None:
        from library.models import AnalysisConfig
        config = AnalysisConfig.load()
    mode = getattr(category, "cue_out_mode_override", None) or getattr(config, "cue_out_mode", OFF)
    if mode == DIGITAL:
        return DIGITAL, None
    if mode != THRESHOLD:
        return OFF, None
    override = getattr(category, "cue_out_threshold_db_override", None)
    return THRESHOLD, float(override if override is not None else config.cue_out_threshold_db)


def settings_for_track(track_id) -> tuple:
    from library.models import Category
    return settings_for(Category.objects.filter(tracks=track_id).first())


def job_settings(settings) -> dict:
    """What an analysis job records. Nothing while it is off: the settings are then those of earlier releases."""
    mode, threshold = settings
    return {} if mode == OFF else {"cue_out": mode, "cue_out_db": threshold, "cue_out_detector": VERSION}


def without_job_settings(configuration) -> dict:
    return {name: value for name, value in (configuration or {}).items() if not name.startswith("cue_out")}


def calculation(table, identity, settings) -> dict:
    """The value to hand to the cue-marker authority: ``{MARKER: seconds}``, ``{MARKER: None}`` (there is none, or the
    feature is off) or ``{}`` (this analysis cannot tell, so an existing value of the same audio stays)."""
    mode, threshold = settings
    if mode == OFF:
        return {MARKER: None}
    if not usable(table, identity):
        return {}
    return {MARKER: propose(table, identity, mode, threshold)}
