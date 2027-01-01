from django.apps import AppConfig
from django.db.models.signals import post_migrate, pre_delete


def _begin_new_music(sender, using, **kwargs):
    """After a migration: what is in the Library now is not new music (library.services.new_music)."""
    from library.models import RotationPolicy
    if using == "default" and RotationPolicy._meta.db_table in _tables(using):
        RotationPolicy.ensure()


def _tables(using):
    from django.db import connections
    return connections[using].introspection.table_names()


class LibraryConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'library'

    def ready(self):
        # Wire the group-access cache invalidation signals now that
        # the app registry is fully loaded. Safe to call twice --
        # library/middleware.py also tries at import time (for the
        # case where it's imported before AppConfig.ready runs, e.g.
        # inline test setup), and post_save.connect is idempotent
        # with weak=False plus the same receiver identity.
        # 2.22B: VoiceTrack and ProductionMedia must share one database (B22).
        from library import checks  # noqa: F401 -- registers the system check
        from library.services import track_deletion
        track_deletion.register_signals()
        post_migrate.connect(_begin_new_music, sender=self, dispatch_uid="library.new_music.baseline")
        from library.services import new_music
        pre_delete.connect(new_music.remember, sender=self.get_model("Track"), dispatch_uid="library.new_music.remember")

        # 2.22B: evergreen VoiceTrack is the first iPortal recorder consumer.
        from production.recorder import registry as recorder_registry
        from library.iportal import ADAPTER as voicetrack_recorder_adapter
        recorder_registry.register(voicetrack_recorder_adapter)

        from library.middleware import _wire_signals, _wire_station_tz_signals
        try:
            _wire_signals()
        except Exception:
            pass
        try:
            _wire_station_tz_signals()
        except Exception:
            pass
