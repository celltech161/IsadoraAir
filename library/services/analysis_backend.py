"""Which audio analysis a track gets: the one resolver for every analysis entry point.

In order: the category's own ``Category.analysis_backend``; the station's choice in Django Admin > Analysis
Configuration (``AnalysisConfig.track_analysis_backend``); and, while that says "follow", the ``TRACK_ANALYSIS_BACKEND``
setting of the process doing the analysis (its environment or the station's ``.env``, read when it starts).

Guarded publication (``media_publication``) resolves it from the destination's category folder before the strict decode,
and ``analyze_tracks.analyze_one_track`` -- used by library synchronization, periodic and manual analysis and
Re-analyze -- from the track's category. Each resolves it once, when the operation begins, so a change of the setting
applies to the next one. A strict decode prepared by guarded publication carries its own backend, which stays
authoritative for that transaction, and so does the backend a background job recorded for its attempt.
"""
from __future__ import annotations

from django.conf import settings

BACKENDS = ("legacy", "d4p")
SOURCE_ADMIN, SOURCE_ENV = "admin", "env"


def environment_default() -> str:
    """This process's setting (an unsupported value is passed on, so callers refuse it as before)."""
    return getattr(settings, "TRACK_ANALYSIS_BACKEND", "legacy")


def station_default(config=None) -> tuple[str, str]:
    """``(backend, source)`` for categories without an override. ``config``: the AnalysisConfig, if the caller has it.

    A service that an update did not restart may load this file beside its older AnalysisConfig, which has no such
    field: it keeps to its environment until it is restarted."""
    if config is None:
        from library.models import AnalysisConfig

        config = AnalysisConfig._base_manager.filter(pk=1).first()
    chosen = getattr(config, "track_analysis_backend", None)
    return (chosen, SOURCE_ADMIN) if chosen in BACKENDS else (environment_default(), SOURCE_ENV)


def resolve(override, config=None) -> str:
    return override if override in BACKENDS else station_default(config)[0]


def for_category_code(code) -> str:
    from library.models import Category

    return resolve(Category.objects.filter(code=code).values_list("analysis_backend", flat=True).first())


def for_track(track_id) -> str:
    from library.models import Track

    return resolve(Track._base_manager.filter(pk=track_id).values_list("category__analysis_backend", flat=True)
                   .first())
