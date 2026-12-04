"""Station audio pipeline sample rates IsadoraAir supports.

Django-free so any component can compare against it. This restricts only the
station's internal pipeline rate (AudioPipeline.sample_rate). Imported media,
decoding and resampling, analysis, codec and transport rates, Remote DJ and
external processor (StereoTool, MPX) rates are independent of it.
"""

SUPPORTED_SAMPLE_RATES = (44100, 48000)
DEFAULT_SAMPLE_RATE = 48000
SAMPLE_RATE_CHOICES = [(44100, "44.1 kHz"), (48000, "48 kHz")]

SAMPLE_RATE_HELP = (
    "IsadoraAir supports station pipeline rates of 44.1 kHz and 48 kHz; 48 kHz is the "
    "recommended general-purpose default. Changing the station rate requires coordinated "
    "reconciliation of the engine, audio hardware (ALSA), streaming encoders, the Aircheck "
    "recorder and external audio processors such as StereoTool."
)


def is_supported(rate):
    return rate in SUPPORTED_SAMPLE_RATES


def label(rate):
    """Human label for any stored rate, supported or not."""
    return f"{rate / 1000:g} kHz"
