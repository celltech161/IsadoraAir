"""The name of the one audio analysis: D4-P (``library.services.stereo_analysis``).

Until r0197 a station could choose between it and the legacy analysis: for a category (``Category.analysis_backend``), for the
station (``AnalysisConfig.track_analysis_backend``) and in its ``.env`` (``TRACK_ANALYSIS_BACKEND``). All three are ignored now.
The two columns stay in the database for services that an update does not restart: those still read them.

The functions stay too. The separately deployed ingest scripts ask ``for_category_code``, and a service of an earlier release may
load this file beside its older modules. See docs/MEDIA_ANALYSIS.md."""
from __future__ import annotations

D4P = "d4p"
BACKENDS = (D4P,)


def for_category_code(code) -> str:
    return D4P


def for_track(track_id) -> str:
    return D4P


def resolve(override=None, config=None) -> str:
    return D4P
