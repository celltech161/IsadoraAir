"""Validated, immutable configuration for new manual recordings."""

from dataclasses import dataclass
from enum import Enum

FRAME_BYTES = 4                       # native stereo S16LE
RATES = (44100, 48000)
MAX_HANDLE_SECONDS = 15
STARTUP_BUFFER_SECONDS = 5

# Retained capture memory for placing a boundary in the past. Independent of the
# configured manual pre-roll, which still decides what a manual recording keeps.
RING_SECONDS = 120
# A program-mode recording hands audio to its encoder only once it is this old,
# so that a Stop up to this far in the past can still cut exactly.
HOLD_BACK_SECONDS = 3
# A requested instant older than this, or a Stop further ahead, is invalid.
MAX_PLACEMENT_AGE_SECONDS = 25 * 3600
MAX_STOP_LEAD_SECONDS = 60

# Maximum recording span, in whole minutes, including handles, gaps and continuation legs.
DEFAULT_MAX_DURATION_MINUTES = 240
MIN_MAX_DURATION_MINUTES = 30
MAX_MAX_DURATION_MINUTES = 1440
MAX_DURATION_STEP_MINUTES = 30
SECONDS_PER_MINUTE = 60                # tests replace this to accelerate long limits


class Preset(str, Enum):
    HE_AAC_V2_64 = "he-aacv2-64"
    AAC_LC_256 = "aac-lc-256"
    MP3_320 = "mp3-320"
    FLAC = "flac"


# Encoder target bit rates. FLAC has none: its compressed size varies with the audio.
PRESET_BITRATES = {Preset.HE_AAC_V2_64: 64000, Preset.AAC_LC_256: 256000, Preset.MP3_320: 320000}


def limit_seconds(max_duration_minutes):
    """The enforced span for a configured limit, or None for a recording accepted without one."""
    return None if max_duration_minutes is None else max_duration_minutes * SECONDS_PER_MINUTE


@dataclass(frozen=True)
class Config:
    rate: int
    preset: Preset = Preset.HE_AAC_V2_64
    pre_roll: int = 5
    post_roll: int = 5
    enabled: bool = True
    # None only for a continuation of a recording accepted before limits existed.
    max_duration_minutes: int | None = DEFAULT_MAX_DURATION_MINUTES

    def __post_init__(self):
        limit = self.max_duration_minutes
        if limit is not None and (type(limit) is not int
                                  or not MIN_MAX_DURATION_MINUTES <= limit <= MAX_MAX_DURATION_MINUTES
                                  or limit % MAX_DURATION_STEP_MINUTES):
            raise ValueError("maximum recording duration must be 30 to 1440 minutes in steps of 30")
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
