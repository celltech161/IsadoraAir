"""A frame-aligned ring. Its caller serializes append, reset and snapshot."""
from collections import deque
from dataclasses import dataclass

from aircheck.manual.config import FRAME_BYTES


NS_PER_SECOND = 10**9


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
        return True

    def evidence(self):
        method = "delivered_capture_boundary" if self.deadline_ns is None else "projected_pcm_boundary"
        return {"method": method if self.sample is not None else "unverified_capture_boundary",
                "sample": self.sample, "deadline_ns": self.deadline_ns, "confirmed_by": self.confirmed_by}


class Ring:
    def __init__(self, capacity):
        self.capacity = capacity
        self.reset()

    def reset(self):
        self.generation = None
        self.end = 0
        self.frames = 0
        self.blocks = deque()

    def append(self, generation, first, frames, data):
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
