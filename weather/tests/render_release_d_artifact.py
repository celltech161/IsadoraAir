"""Renders Release D's administration pages and endpoint replies for the host-side browser check
(docs/iweather_release_d/browser_check.py). Not auto-discovered (no test_ prefix); run it by label:

    production/tests/run_with_validation_service.sh <python> manage.py test weather.tests.render_release_d_artifact

Playwright cannot launch inside the test sandbox, so the pages and the REAL replies of the upload and browse
endpoints are printed between markers and replayed to a real Chromium on the host. Disposable data only."""
import base64
import datetime
import importlib
import json
import shutil
import subprocess
import tempfile
from pathlib import Path

from django.apps import apps
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db.migrations.operations import RunPython
from django.test import TestCase, override_settings
from django.urls import reverse

import authz.migrations
from weather.models import WeatherAlertType

from .test_rbds_radiotext import WeatherDataMixin


def seed_capabilities():
    for path in sorted(Path(authz.migrations.__path__[0]).glob("0*.py")):
        for operation in importlib.import_module(f"authz.migrations.{path.stem}").Migration.operations:
            if isinstance(operation, RunPython):
                operation.code(apps, None)


def emit(name, payload):
    raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    print(f"\nARTIFACT {name} {base64.b64encode(raw).decode()}")


class RenderReleaseD(WeatherDataMixin, TestCase):
    def test_render(self):
        seed_capabilities()
        root = Path(tempfile.mkdtemp(prefix="isadoraair-rd-render-"))
        self.addCleanup(shutil.rmtree, root, True)
        beds = root / "carts" / "weather-beds"
        setting = override_settings(WEATHER_MUSIC_BED_DIR=str(beds), SECURE_SSL_REDIRECT=False,
                                    FX_CART_BROWSE_ROOTS=[("carts", "FX Carts", str(root / "carts"))])
        setting.enable()
        self.addCleanup(setting.disable)
        tone = root / "bed.flac"
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=330:duration=12",
                        str(tone)], check=True, timeout=60)
        self.gateway(at=datetime.datetime.now(datetime.timezone.utc))
        self.configure(rbds_weather_mode="split")
        WeatherAlertType.objects.get_or_create(name="Tornado Warning", defaults={"announce": True})
        user = User.objects.create_superuser("rd-render", "rd@example.invalid", "pw")
        self.client.force_login(user)

        emit("config.html", self.client.get(reverse("admin:weather_weatherconfig_change", args=[self.cfg.pk])).content)
        emit("alerttypes.html", self.client.get(reverse("admin:weather_weatheralerttype_changelist")).content)
        emit("rbds_add.html", self.client.get(reverse("admin:rbds_rbdsmessage_add")).content)

        emit("jsi18n.js", self.client.get(reverse("admin:jsi18n")).content)
        regen = self.client.get(reverse("admin:weather_weatherconfig_regenerate", args=["1day"]))
        emit("regenerate_status.json", {"status": regen.status_code, "body": regen.json()})
        upload = reverse("admin:weather_weatherconfig_music_bed_upload")
        refused = self.client.post(upload, {"file": SimpleUploadedFile("notes.mp3", b"this is not audio")})
        emit("upload_refused.json", {"status": refused.status_code, "body": refused.json()})
        accepted = self.client.post(upload, {"file": SimpleUploadedFile("bed.flac", tone.read_bytes())})
        emit("upload_ok.json", {"status": accepted.status_code, "body": accepted.json(),
                                "url": upload, "stored": sorted(p.name for p in beds.glob("*"))})
        browse = reverse("admin:weather_weatherconfig_music_bed_browse")
        listing = self.client.get(browse)
        emit("browse_root.json", {"status": listing.status_code, "body": listing.json(), "url": browse})
        self.assertEqual((refused.status_code, accepted.status_code, listing.status_code), (400, 200, 200))
