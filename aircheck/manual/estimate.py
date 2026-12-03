"""Storage estimates for a selected maximum recording duration.

Mirrored by static/aircheck/admin_max_duration.js, which updates the same text.
"""

from aircheck.manual.config import FRAME_BYTES, PRESET_BITRATES, Preset


def duration_label(minutes):
    hours, rest = divmod(minutes, 60)
    parts = ([f"{hours} h"] if hours else []) + ([f"{rest} min"] if rest else [])
    return " ".join(parts) or "0 min"


def size_label(size):
    return f"{size / 10**9:.2f} GB" if size >= 10**9 else f"{size / 10**6:.1f} MB"


def describe(minutes, preset, rate):
    try:
        minutes, preset = int(minutes), Preset(preset)
    except (TypeError, ValueError):
        return "Select a preset and duration to see a storage estimate."
    text = f"{duration_label(minutes)} ({minutes} minutes). "
    bitrate = PRESET_BITRATES.get(preset)
    if bitrate:
        return text + (f"About {size_label(bitrate // 8 * minutes * 60)} per recording at this preset's "
                       f"{bitrate // 1000} kbps, plus container overhead.")
    text += "FLAC is compressed and its size varies with the audio, so there is no fixed estimate. "
    if not rate:
        return text + "The uncompressed PCM reference needs the station sample rate."
    return text + (f"For reference only, uncompressed {rate} Hz stereo PCM of this length is "
                   f"{size_label(rate * FRAME_BYTES * minutes * 60)}; that is not a FLAC size or a guaranteed maximum.")
