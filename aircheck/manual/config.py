"""Validated, immutable configuration for new manual recordings."""

from dataclasses import dataclass
from enum import Enum

FRAME_BYTES = 4                       # native stereo S16LE
RATES = (44100, 48000)
MAX_HANDLE_SECONDS = 15
STARTUP_BUFFER_SECONDS = 5


class Preset(str, Enum):
    HE_AAC_V2_64 = "he-aacv2-64"
    AAC_LC_256 = "aac-lc-256"
    MP3_320 = "mp3-320"
    FLAC = "flac"


@dataclass(frozen=True)
class Config:
    rate: int
    preset: Preset = Preset.HE_AAC_V2_64
    pre_roll: int = 5
    post_roll: int = 5
    enabled: bool = True

    def __post_init__(self):
        if type(self.rate) is not int or self.rate not in RATES:
            raise ValueError("manual Aircheck requires native 44100 or 48000 Hz stereo")
        if not isinstance(self.preset, Preset):
            raise ValueError("unsupported manual Aircheck preset")
        for value in (self.pre_roll, self.post_roll):
            if type(value) is not int or not 0 <= value <= MAX_HANDLE_SECONDS:
                raise ValueError("pre-roll and post-roll must independently be whole seconds from 0 to 15")
        if type(self.enabled) is not bool:
            raise ValueError("enabled must be a boolean")


@dataclass(frozen=True)
class ContinuationPolicy:
    """Policy and identity contract for M2. M1 does not automatically resume."""

    enabled: bool = True
    max_interruption_seconds: int = 30 * 60
    max_legs: int = 10
    rolling_window_seconds: int = 24 * 3600
