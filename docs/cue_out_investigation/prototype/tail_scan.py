"""PROTOTYPE, not product code: where does the final silence of decoded audio begin?

``TailScan`` watches the native-rate PCM that already streams through ``audio_identity.PCMIdentity`` (interleaved stereo
signed 32-bit). For digital silence and for every whole dBFS level of LEVELS it remembers the position after the last frame
in which either channel's sample peak exceeds that level. That one table answers every threshold later without a decode.

Later audio always replaces an earlier answer, so an internal pause can never be one. That also makes it cheap: a chunk
louder than the loudest level supersedes everything before it, so such a chunk only gets a peak measurement and waits
unscanned. Exact positions are looked for (from the back) in quiet chunks and, at the end, in the last loud one.
"""
import math

LEVELS = tuple(range(-40, -121, -1))        # dBFS, loudest first; digital silence is kept separately
FRAME_BYTES = 8
STEP_FRAMES = 4096
MAX_PENDING = 4
# ffmpeg's "-ac 2" writes a mono source to both channels 3.01 dB lower than it is (and than GStreamer plays it).
MONO_GAIN = math.sqrt(0.5)


class TailScan:
    def __init__(self, rate, source_channels=2):
        import numpy
        self.numpy, self.rate = numpy, rate
        gain = MONO_GAIN if source_channels == 1 else 1.0
        # Ascending integer limits: digital silence (0), then -120 ... -40 dBFS.
        self.limits = numpy.array([0] + [int(10 ** (db / 20) * gain * 2 ** 31) for db in reversed(LEVELS)], numpy.int64)
        self.last = [0] * len(self.limits)     # frames up to and including the last one above the limit
        self.frames = 0
        self.rest = b""
        self.pending = []                      # (first frame, samples): the last loud chunk and a few quiet ones

    def add(self, chunk):
        np = self.numpy
        if self.rest:
            chunk = self.rest + bytes(chunk)
        whole = len(chunk) // FRAME_BYTES
        self.rest = bytes(chunk[whole * FRAME_BYTES:])
        if not whole:
            return
        samples = np.frombuffer(bytes(chunk), "<i4", whole * 2)     # an own copy: the caller may reuse its buffer
        if max(int(samples.max()), -int(samples.min())) > int(self.limits[-1]):
            self.pending.clear()
        self.pending.append((self.frames, samples.reshape(whole, 2)))
        self.frames += whole
        if len(self.pending) > MAX_PENDING:
            self._settle()

    def _settle(self):
        for first, samples in self.pending:
            self._scan(first, samples)
        self.pending.clear()

    def _scan(self, first, samples):
        np = self.numpy
        end, found = len(samples), 0                  # limits[:found] already have their last frame in this chunk
        while end and found < len(self.limits):
            start = max(0, end - STEP_FRAMES)
            block = samples[start:end]
            high = np.maximum(block.max(axis=1).astype(np.int64), -block.min(axis=1).astype(np.int64))
            above = np.maximum.accumulate(high[::-1])          # loudest peak from here to the end of the block
            places = np.searchsorted(above, self.limits[found:], side="right")
            for place in places.tolist():
                if place == len(above):
                    break                                      # and so for every higher limit in this block
                self.last[found] = first + end - place
                found += 1
            end = start

    def ends(self):
        """{None (digital silence) or dBFS: seconds at which the silence below that level begins}."""
        self._settle()
        keys = [None, *reversed(LEVELS)]
        return {key: last / self.rate for key, last in zip(keys, self.last)}

    @property
    def duration(self):
        return self.frames / self.rate


def cue_out(scan_ends, duration, threshold, *, minimum=0.5, hold=0.05, not_before=0.0):
    """The proposed automatic Cue Out, or None (play to the end of the file).

    ``threshold``: None for digital silence only, else dBFS; a fraction uses the next quieter whole level. ``hold`` keeps
    that much after the last audible sample. ``not_before``: Next Start and the other markers Cue Out must not precede.
    Audio with no sample above the threshold gets no Cue Out: that is a fault to look at, not a tail."""
    if threshold is not None:
        threshold = max(LEVELS[-1], min(LEVELS[0], math.floor(threshold)))
    end = scan_ends[threshold]
    if end <= 0:
        return None
    value = max(end + hold, not_before)
    return value if duration - value >= minimum else None
