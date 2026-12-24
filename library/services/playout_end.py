"""Where playout ends a Track: its Cue Out, or the end of its file (roadmap 2.29 Cue Out, phase C; docs/CUE_OUT.md).

The engine asks once per deck, while it opens the file (``resolve``), under the same publication locks. Anything doubtful
means the end of the file: a Track that plays a silent tail is a nuisance, a Track that is cut short is a fault on air.

Whether Cue Outs count at all is the station's choice in Django Admin > Analysis Configuration
(``AnalysisConfig.cue_out_playout``); while that says "follow", ``settings.PLAYOUT_CUE_OUT_ENABLED`` (station ``.env``, off by
default, read when the process starts). The engine reads it when it loads a Track and keeps the answer for that
occurrence, so a change never moves the end of a Track that is already on a deck."""
from __future__ import annotations

import math
from pathlib import Path

from django.conf import settings

#: A deck that starts this far behind its Cue Out was sent there on purpose (an operator's seek): it plays to the end of
#: the file. A smaller difference is only the uncertainty of a saved position.
BEYOND_SECONDS = 0.5

#: Files whose reported position is exact after a seek. In an MP3 it is an estimate: usually 0.2 s off, but by minutes in a
#: variable-rate file without a seek table (measured with GStreamer 1.28; docs/cue_out_phase_c/HANDOFF.md).
EXACT_AFTER_SEEK = {".flac", ".wav", ".m4a"}


SOURCE_ADMIN, SOURCE_ENV = "admin", "env"


def environment_setting() -> bool:
    return bool(getattr(settings, "PLAYOUT_CUE_OUT_ENABLED", False))


def setting(config=None) -> tuple[bool, str]:
    """``(enabled, source)`` now. ``config``: the AnalysisConfig, if the caller has it; otherwise one primary-key read."""
    if config is None:
        from library.models import AnalysisConfig

        config = AnalysisConfig._base_manager.filter(pk=1).first()
    chosen = getattr(config, "cue_out_playout", None)
    if chosen in ("enabled", "disabled"):
        return chosen == "enabled", SOURCE_ADMIN
    return environment_setting(), SOURCE_ENV


def _position(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def verdict(track, *, current_revision) -> tuple[float | None, str]:
    """``(seconds, "")`` if playout may end this freshly read Track at its Cue Out, else ``(None, why not)``.

    ``current_revision()`` gives the decoded-audio revision of the Track's present file, or None if nothing proves it. It may be a
    ``range:...`` revision (docs/RANGE_ANALYSIS.md): the marker must then name the same one. That proves which audio the
    marker was measured on, never that the recording is complete."""
    from library.services import cue_markers as cm

    end = _position(getattr(track, cm.CUE_OUT))
    if end is None:
        return None, "no Cue Out"
    final = {name: getattr(track, name) for name in cm.MARKERS}
    row = {**final, "cue_marker_state": track.cue_marker_state, "waveform_path": track.waveform_path}
    protection = cm.protection_of(cm.CUE_OUT, row)
    if protection not in (cm.LOCKED, cm.UNLOCKED):
        return None, f"its Cue Out is not approved for this audio ({protection})"
    if cm.validate(final, {cm.CUE_OUT}, track.duration_seconds):
        return None, "its Cue Out contradicts another cue point or the length of the file"
    if end <= (_position(track.cue_in_seconds) or 0.0):
        return None, "its Cue Out is not behind its Cue In"
    outro = _position(track.outro_starts_seconds)
    if outro is not None and outro >= end:
        return None, "its Cue Out leaves no room for Outro Starts"
    recorded, current = track.cue_marker_state[cm.CUE_OUT].get("audio_revision"), current_revision()
    if protection == cm.LOCKED:
        # An operator's decision is tied to the audio it was made for, if that was known then.
        if recorded and recorded != current:
            return None, "its Cue Out was approved for other audio, or the file changed since its last analysis"
    elif current is None or recorded != current:
        return None, "nothing proves that its Cue Out was calculated from the present audio"
    return end, ""


def resolve(track) -> tuple[float | None, str]:
    """``verdict`` for the file a deck is about to open. ``track`` may be a queued copy that is up to an hour old, so the
    Cue Out is read again; it must also suit the copy's Next Start, which is what the engine goes by."""
    from library.models import Track
    from library.services import waveform_cache

    fresh = Track._base_manager.filter(pk=track.pk).first()
    if fresh is None or fresh.filepath != track.filepath:
        return None, "the Track was removed or moved"
    end, reason = verdict(fresh, current_revision=lambda: waveform_cache.measured_audio_revision(fresh))
    queued = _position(track.next_start_seconds)
    if end is not None and queued is not None and queued > end:
        return None, "the queued Next Start lies behind its Cue Out"
    return end, reason


def after_seek(end, started_at, filepath) -> tuple[float | None, str]:
    """The same for a deck that starts at ``started_at`` seconds because of a seek, a resume or a restart."""
    if end is None:
        return None, ""
    if Path(filepath).suffix.lower() not in EXACT_AFTER_SEEK:
        return None, "positions in this file format are not exact after a seek"
    if started_at > end + BEYOND_SECONDS:
        return None, "it was started behind its Cue Out"
    return end, ""
