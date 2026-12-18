"""Which audio analysis a track gets: the one resolver for every analysis entry point.

``Category.analysis_backend`` overrides the process-wide ``TRACK_ANALYSIS_BACKEND`` setting for the tracks of one
category; NULL inherits it.  Guarded publication (``media_publication``) resolves it from the destination's category
folder before the strict decode, and ``analyze_tracks.analyze_one_track`` -- used by library synchronization,
periodic and manual analysis and Re-analyze -- from the track's category.  A strict decode prepared by guarded
publication carries its own backend, which stays authoritative for that transaction.

Because NULL means "whatever this process is configured with", a scoped process setting (the Enhanced Sessions
pilot runs with ``TRACK_ANALYSIS_BACKEND=d4p`` in its own environment) keeps working for categories without an
override.
"""
from __future__ import annotations

from django.conf import settings

BACKENDS = ("legacy", "d4p")


def process_default() -> str:
    """The process-wide setting (an unsupported value is passed on, so callers refuse it as before)."""
    return getattr(settings, "TRACK_ANALYSIS_BACKEND", "legacy")


def resolve(override) -> str:
    return override if override in BACKENDS else process_default()


def for_category_code(code) -> str:
    from library.models import Category

    return resolve(Category.objects.filter(code=code).values_list("analysis_backend", flat=True).first())


def for_track(track_id) -> str:
    from library.models import Track

    return resolve(Track._base_manager.filter(pk=track_id).values_list("category__analysis_backend", flat=True)
                   .first())
