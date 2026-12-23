"""PROTOTYPE: r0174's own D4-P analysis with a TailScan on its identity stream. No extra decode, no product change."""
import contextlib
from library.services import audio_identity, stereo_analysis
from tail_scan import TailScan


@contextlib.contextmanager
def attached(channels, scan_class=TailScan, collected=None):
    original = audio_identity.PCMIdentity

    class Scanning(original):
        def __init__(self, rate):
            super().__init__(rate)
            self.scan = scan_class(rate, channels)
            if collected is not None:
                collected.append(self.scan)

        def add(self, chunk):
            super().add(chunk)
            self.scan.add(chunk)
    audio_identity.PCMIdentity = Scanning
    try:
        yield
    finally:
        audio_identity.PCMIdentity = original


def analyze(path, channels, settings=(4410, 0.05, 1000), scan_class=TailScan):
    collected = []
    with attached(channels, scan_class, collected):
        result = stereo_analysis.analyze(path, audio_identity.stat_source(path), *settings)
    return result, collected[-1]
