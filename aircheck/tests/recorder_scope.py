"""Test helper: a recording whose destination is the scope the recorder's own storage binding records, not a
simplified stand-in. ``PublicationStore`` is built on the real directory (only its refusal of the sandbox's
temporary filesystem is lifted) and the fixture stores exactly what ``binding.scope()`` returned."""
import os
from unittest.mock import patch

from aircheck.manual import storage
from aircheck.models import ManualRecording


def real_scope(folder) -> dict:
    """{"path", "mount", "root_inode"} as the recorder persists it for ``folder``."""
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        source = storage._mount_source(storage._identity(fd)[0])
    finally:
        os.close(fd)
    with patch.object(storage, "volatile_reason", return_value=None):
        store = storage.PublicationStore(str(folder), source)
    try:
        return store.binding.scope()
    finally:
        store.binding.close()


class RealRecorderScope:
    """Mixin for FileFixture subclasses: every recording gets the real publication binding for its folder."""

    def recording(self, *occurrences, folder=None, open_=False):
        root = super().recording(*occurrences, folder=folder, open_=open_)
        applied = dict(root.applied, destination=real_scope(folder or self.folder))
        ManualRecording.objects.filter(pk=root.pk).update(applied=applied)
        root.applied = applied
        return root
