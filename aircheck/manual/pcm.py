"""A frame-aligned ring and sample placement. Its caller serializes access.

Capture positions are placed either at a command's arrival (monotonic time) or
at a requested wall-clock instant. A requested instant is only ever placed from
capture evidence recorded about the same stretch of audio: each retained anchor
carries the wall-to-monotonic offset that was true when that audio was read.
"""
from collections import deque
from dataclasses import dataclass

from aircheck.manual.config import FRAME_BYTES


NS_PER_SECOND = 10**9
# Wall time may be slewed (at most about 0.2 ms per native period) but a larger
# change of the wall-to-monotonic offset between two reads is a clock step.
CLOCK_STEP_NS = 50_000_000


class PlacementError(ValueError):
    """The capture evidence cannot place the requested instant. The text is the reason."""


@dataclass(frozen=True)
class Anchor:
    """One witnessed correspondence of sample index, monotonic time and wall time."""

    sample: int
    mono_ns: int
    offset_ns: int          # wall minus monotonic when this position was read

    @classmethod
    def read(cls, raw):
        raw = raw or {}
        values = (raw.get("sample"), raw.get("htstamp_ns"), raw.get("realtime_ns"),
                  raw.get("realtime_mono_ns", raw.get("read_return_ns")))
        if any(type(value) is not int for value in values):
            return None
        sample, mono_ns, wall_ns, wall_mono_ns = values
        return cls(sample, mono_ns, wall_ns - wall_mono_ns)

    @property
    def utc_ns(self):
        return self.mono_ns + self.offset_ns

    def utc_of(self, sample, rate):
        return self.utc_ns + (sample - self.sample) * NS_PER_SECOND // rate

    def mono_of(self, sample, rate):
        return self.mono_ns + (sample - self.sample) * NS_PER_SECOND // rate

    def sample_at(self, utc_ns, rate):
        return self.sample + (utc_ns - self.utc_ns) * rate // NS_PER_SECOND

    def evidence(self):
        return {"sample": self.sample, "htstamp_ns": self.mono_ns, "utc_offset_ns": self.offset_ns}


@dataclass(frozen=True)
class Location:
    """Where a requested wall instant falls. ``sample`` may precede retained audio."""

    sample: int
    where: str              # "retained", "before_retained" or "future"
    anchor: Anchor
    extrapolated: bool
    clock_steps: int


@dataclass
class Boundary:
    """Placement in one capture generation, with a bounded pending projection."""

    sample: int | None
    anchor: dict | None
    requested_ns: int
    rate: int
    period: int = 0
    deadline_ns: int | None = None
    confirmed_by: dict | None = None
    # Set only for a placement at a requested wall instant.
    requested_utc_ns: int | None = None
    requested_sample: int | None = None
    extrapolated: bool = False
    clock_steps: int = 0
    offset_ns: int | None = None
    clock_stepped: bool = False

    @staticmethod
    def project(anchor, requested_ns, rate):
        timestamp = (anchor or {}).get("htstamp_ns")
        sample = (anchor or {}).get("sample")
        if type(timestamp) is not int or type(sample) is not int:
            return None
        return sample + (requested_ns - timestamp) * rate // NS_PER_SECOND

    @classmethod
    def select(cls, delivered, anchor, requested_ns, rate, period, stall_periods, *, minimum=0):
        if not period:
            return cls(delivered, anchor, requested_ns, rate)
        if not anchor or type(anchor.get("read_return_ns")) is not int:
            return cls(None, anchor, requested_ns, rate, period)
        quantum_ns = period * NS_PER_SECOND // rate
        age = requested_ns - anchor["read_return_ns"]
        projected = cls.project(anchor, requested_ns, rate)
        # A normal command can use the delivered boundary within one native period.
        # The hardware position includes the frames ALSA reported still unread.
        nearby = projected is None or abs(projected - delivered) <= period
        if abs(age) <= quantum_ns and nearby and minimum <= delivered:
            return cls(delivered, anchor, requested_ns, rate)
        horizon = stall_periods * quantum_ns
        if projected is not None and projected >= delivered and abs(age) < horizon:
            target = max(projected, minimum)
            if target - delivered <= period * stall_periods:
                return cls(target, anchor, requested_ns, rate, period, requested_ns + horizon)
        return cls(None, anchor, requested_ns, rate, period)

    @property
    def pending(self):
        return self.deadline_ns is not None and self.confirmed_by is None

    def confirm(self, end, anchor):
        if self.pending and end >= self.sample:
            projected = self.project(anchor, self.requested_ns, self.rate)
            if projected is not None:
                if abs(projected - self.sample) > self.period:
                    return False
                self.confirmed_by = anchor
                witness = Anchor.read(anchor)
                if (self.offset_ns is not None and witness is not None
                        and abs(witness.offset_ns - self.offset_ns) > CLOCK_STEP_NS):
                    self.clock_stepped = True
        return True

    def evidence(self):
        method = "delivered_capture_boundary" if self.deadline_ns is None else "projected_pcm_boundary"
        if self.requested_utc_ns is not None and self.deadline_ns is None:
            method = "timestamp_placed_pcm_boundary"
        result = {"method": method if self.sample is not None else "unverified_capture_boundary",
                  "sample": self.sample, "deadline_ns": self.deadline_ns, "confirmed_by": self.confirmed_by}
        if self.requested_utc_ns is not None:
            result.update(requested_utc_ns=self.requested_utc_ns, requested_sample=self.requested_sample,
                          extrapolated=self.extrapolated, clock_steps_in_ring=self.clock_steps,
                          clock_stepped_while_pending=self.clock_stepped, utc_offset_ns=self.offset_ns)
        return result


def utc_at(anchors, sample, rate, period, stall_periods):
    """The wall time of a sample position, from evidence about that stretch of audio.

    ``anchors`` are in capture order. Returns ``(utc_ns, evidence)``; ``utc_ns`` is
    None, and the evidence says why, when no anchor is near enough or the neighbours
    belong to different clock segments. A later clock offset is never applied to
    earlier audio.
    """
    def unknown(status, reason):
        return None, {"status": status, "reason": reason, "sample": sample}

    before = after = None
    same = []                       # catch-up reads can report one hardware position twice
    for anchor in anchors:
        if anchor.sample < sample:
            before = anchor
        elif anchor.sample == sample:
            same.append(anchor)
        else:
            after = anchor
            break
    if same:
        offsets = [anchor.offset_ns for anchor in same]
        if max(offsets) - min(offsets) > CLOCK_STEP_NS:
            return unknown("ambiguous", "capture_clock_step")
        dates = [anchor.utc_ns for anchor in same]
        if period and max(dates) - min(dates) > period * NS_PER_SECOND // rate:
            return unknown("ambiguous", "capture_timestamp_inconsistent")
        near = same[0]
    elif before and after:
        if abs(after.offset_ns - before.offset_ns) > CLOCK_STEP_NS:
            return unknown("ambiguous", "capture_clock_step")
        if period and abs(before.utc_of(sample, rate) - after.utc_of(sample, rate)) > period * NS_PER_SECOND // rate:
            return unknown("ambiguous", "capture_timestamp_inconsistent")
        near = min((before, after), key=lambda a: abs(sample - a.sample))
    else:
        near = after or before
    if near is None:
        return unknown("unavailable", "capture_timestamp_unavailable")
    if abs(sample - near.sample) > (stall_periods * period if period else rate):
        return unknown("unavailable", "capture_timestamp_gap")
    return near.utc_of(sample, rate), {"status": "witnessed", "reason": None, "sample": sample,
                                       "anchor": near.evidence()}


class Ring:
    def __init__(self, capacity):
        self.capacity = capacity
        self.reset()

    def reset(self):
        self.generation = None
        self.end = 0
        self.frames = 0
        self.blocks = deque()
        self.anchors = deque()

    def append(self, generation, first, frames, data, anchor=None):
        if frames <= 0 or len(data) != frames * FRAME_BYTES:
            raise ValueError("invalid stereo PCM frame count")
        if self.generation != generation:
            self.reset()
            self.generation = generation
        if first != self.end:
            raise ValueError("capture PCM is not contiguous")
        self.end += frames
        if self.capacity == 0:
            return
        self.blocks.append(data)
        self.frames += frames
        witness = Anchor.read(anchor)
        if witness is not None and (not self.anchors or witness.mono_ns > self.anchors[-1].mono_ns):
            self.anchors.append(witness)
        self.trim()

    def resize(self, capacity):
        self.capacity = capacity
        self.trim()

    def trim(self):
        while self.frames > self.capacity:
            remove = self.frames - self.capacity
            block = self.blocks.popleft()
            count = len(block) // FRAME_BYTES
            if count > remove:
                self.blocks.appendleft(block[remove * FRAME_BYTES:])
                count = remove
            self.frames -= count
        while self.anchors and self.anchors[0].sample < self.earliest:
            self.anchors.popleft()

    @property
    def earliest(self):
        """The oldest retained sample index."""
        return self.end - self.frames

    def snapshot(self, limit):
        """Return the contiguous suffix with immutable buffers in source order."""
        remaining = min(self.frames, limit)
        first = self.end - remaining
        result = []
        for block in reversed(self.blocks):
            if not remaining:
                break
            take = min(len(block) // FRAME_BYTES, remaining)
            result.append(block[-take * FRAME_BYTES:])
            remaining -= take
        return first, tuple(reversed(result))

    def anchor_near(self, sample):
        """The retained anchor witnessed closest to a sample position."""
        return min(self.anchors, key=lambda anchor: abs(anchor.sample - sample), default=None)

    def locate(self, utc_ns, arrival, rate, period, stall_periods):
        """Place a wall instant on the sample axis of this capture generation.

        ``arrival`` is the command's {"mono_ns", "utc_ns"}. Raises PlacementError
        rather than return a position the evidence cannot support.
        """
        return self.locate_from(self.anchors, self.earliest, self.end, utc_ns, arrival, rate, period, stall_periods)

    @staticmethod
    def locate_from(anchors, earliest, end, utc_ns, arrival, rate, period, stall_periods):
        """The same placement calculation on a snapshot of one generation."""
        if not period:
            raise PlacementError("capture_geometry_unknown")
        if end <= earliest or not anchors:
            raise PlacementError("capture_timestamp_unavailable")
        quantum_ns = period * NS_PER_SECOND // rate
        horizon = stall_periods * quantum_ns
        anchors = list(anchors)
        if abs(arrival["mono_ns"] - anchors[-1].mono_ns) > horizon:
            raise PlacementError("capture_timestamp_stale")
        if abs(arrival["utc_ns"] - arrival["mono_ns"] - anchors[-1].offset_ns) > CLOCK_STEP_NS:
            raise PlacementError("capture_clock_step_unsettled")
        segments = [[anchors[0]]]
        for anchor in anchors[1:]:
            change = anchor.offset_ns - segments[-1][-1].offset_ns
            if change < -CLOCK_STEP_NS:
                # The same wall instant can name two different pieces of audio.
                raise PlacementError("capture_clock_stepped_backward")
            if change > CLOCK_STEP_NS:
                segments.append([anchor])
            else:
                segments[-1].append(anchor)
        steps = len(segments) - 1
        first, last = anchors[0], anchors[-1]
        extrapolated = False
        if utc_ns > last.utc_ns:
            near = last
        elif utc_ns < first.utc_ns:
            near = first
        else:
            segment = next((s for s in segments if s[0].utc_ns <= utc_ns <= s[-1].utc_ns), None)
            if segment is None:
                raise PlacementError("capture_clock_step")
            before = next(a for a in reversed(segment) if a.utc_ns <= utc_ns)
            after = next(a for a in segment if a.utc_ns >= utc_ns)
            if abs(before.sample_at(utc_ns, rate) - after.sample_at(utc_ns, rate)) > period:
                raise PlacementError("capture_timestamp_inconsistent")
            near = min((before, after), key=lambda a: abs(utc_ns - a.utc_ns))
            if abs(utc_ns - near.utc_ns) > horizon:
                raise PlacementError("capture_timestamp_gap")
        sample = near.sample_at(utc_ns, rate)
        if sample > end:
            where = "future"
        elif sample < earliest:
            where = "before_retained"
            extrapolated = utc_ns < first.utc_ns - horizon
        else:
            where = "retained"
            if utc_ns < first.utc_ns - horizon:
                raise PlacementError("capture_timestamp_gap")
        return Location(sample, where, near, extrapolated, steps)

    def timing(self, rate):
        """Spread of the retained anchors against the newest one (qualification evidence)."""
        if not self.anchors:
            return None
        newest = self.anchors[-1]
        residuals = [anchor.sample - newest.sample - (anchor.mono_ns - newest.mono_ns) * rate // NS_PER_SECOND
                     for anchor in self.anchors]
        offsets = [anchor.offset_ns for anchor in self.anchors]
        return {"anchors": len(residuals), "residual_min_frames": min(residuals),
                "residual_max_frames": max(residuals), "utc_offset_spread_ns": max(offsets) - min(offsets)}
