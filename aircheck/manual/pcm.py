"""A frame-aligned ring. Its caller serializes append, reset and snapshot."""
from collections import deque

from aircheck.manual.config import FRAME_BYTES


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
