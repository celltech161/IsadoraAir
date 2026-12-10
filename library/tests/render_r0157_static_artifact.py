"""QA helper (not collected by default test discovery): r0157 roadmap 1.29 browser qualification.

Inside the guarded sandbox it runs the REAL collectstatic into a disposable STATIC_ROOT twice (the release
tree plus a one-file fixture that changes between the runs, so two content generations exist), renders the
pages that load static assets while each generation is current, and prints:

* every page between ``=====BEGIN-<name>=====`` markers;
* ``GENERATIONS`` -- the two identities, oldest first;
* ``STATIC_TREE`` -- the whole STATIC_ROOT as base64 tar.gz, so a browser outside the sandbox can serve
  exactly the published bytes (library/tests/browser_r0157_static_check.py).

    run_with_validation_service.sh <python> manage.py test library.tests.render_r0157_static_artifact

On a tree without content generations (the r0156 baseline) it still renders the pages (GENERATIONS empty).
All data is invented; nothing outside the sandbox is read or written.
"""
import base64
import io
import json
import tarfile
import tempfile
from io import StringIO
from pathlib import Path

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.template.loader import render_to_string
from django.test import Client, RequestFactory, TestCase, override_settings
from django.urls import reverse

from aircheck.models import ManualAircheckConfig
from authz.models import ScheduleAccessConfig


def emit(name, content):
    print(f"\n=====BEGIN-{name}=====\n{content}\n=====END-{name}=====")


ADMIN_PAGES = (
    ("ADMIN_INDEX", "admin:index", ()),
    ("ADMIN_ENCODER_ADD", "admin:encoders_encoder_add", ()),
    ("ADMIN_AUDIO_PIPELINE", "admin:hardware_audiopipeline_change", (1,)),
    ("ADMIN_RBDS", "admin:rbds_rbdsconfig_change", (1,)),
    ("ADMIN_AIRCHECK_CONFIG", "admin:aircheck_manualaircheckconfig_change", (1,)),
    ("ADMIN_WEATHER_CONFIG", "admin:weather_weatherconfig_change", (1,)),
    ("ADMIN_ROTATION_ADD", "admin:library_rotation_add", ()),          # adminsortable2 inline
    ("ADMIN_NAVMENU", "admin:library_navmenuitem_changelist", ()),     # adminsortable2 changelist
)


@override_settings(SECURE_SSL_REDIRECT=False, DEBUG=False)
class RenderR0157Static(TestCase):
    def setUp(self):
        super().setUp()
        base = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="r0157-static-render-")))
        self.static_root = base / "staticfiles"
        self.fixture = base / "fixture"
        self.fixture.mkdir()
        self.enterContext(override_settings(STATIC_ROOT=str(self.static_root),
                                            STATICFILES_DIRS=[("r0157fixture", str(self.fixture))]))
        config = ScheduleAccessConfig.load()
        config.scheduled_enforcement_enabled = False
        config.save()
        ManualAircheckConfig.objects.bulk_create([ManualAircheckConfig(pk=1, enabled=True, pre_roll=5, post_roll=10)])
        for name in ("hardware.AudioPipeline", "rbds.RBDSConfig", "weather.WeatherConfig"):
            from django.apps import apps
            model = apps.get_model(name)
            if hasattr(model, "load"):
                model.load()
        self.staff = get_user_model().objects.create_superuser("render_r0157", "r@example.invalid", "pw")

    def collect(self, version):
        (self.fixture / "marker.js").write_text(f"window.r0157Marker = {version};\n")
        call_command("collectstatic", "--noinput", "--skip-checks", stdout=StringIO(), stderr=StringIO())
        try:
            from isadoraair import static_storage
        except ImportError:
            return None
        if not hasattr(static_storage, "PROCESS_GENERATION"):
            return None
        static_storage.PROCESS_GENERATION.reset()
        return static_storage.generation_identity(static_storage.generation_entries(static_storage.static_sources()))

    def pages(self, suffix):
        client = Client()
        client.force_login(self.staff)
        for name, url in (("CONSOLE", "/"), ("REMOTE_DJ", "/remote-dj/"), ("MONITORING", "/monitoring/"),
                          ("SCHEDULE", "/schedule/"), ("RECORDING", reverse("aircheck:recording"))):
            response = client.get(url)
            self.assertEqual(response.status_code, 200, (name, response.status_code))
            emit(f"{name}-{suffix}", response.content.decode())
        anonymous = Client().get("/login/")
        self.assertEqual(anonymous.status_code, 200)
        emit(f"LOGIN-{suffix}", anonymous.content.decode())
        for name, view, args in ADMIN_PAGES:
            response = client.get(reverse(view, args=args))
            self.assertEqual(response.status_code, 200, (name, response.status_code))
            emit(f"{name}-{suffix}", response.content.decode())
        request = RequestFactory().get("/iportal/workstation/demo/")
        request.user = self.staff
        page = render_to_string("production/iportal/workstation.html", {
            "recording_context": "{}", "api": {}, "adapter": None,
            "page": {"draft_namespace": "demo", "vu_min_db": -40.0}}, request=request)
        emit(f"IPORTAL-{suffix}", page)

    def test_render(self):
        first = self.collect(1)
        self.pages("G1")
        second = self.collect(2)
        self.pages("G2")
        emit("GENERATIONS", json.dumps([g for g in (first, second) if g]))
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
            tar.add(self.static_root, arcname="staticfiles")
        emit("STATIC_TREE", base64.b64encode(buffer.getvalue()).decode("ascii"))
        console = Client()
        console.force_login(self.staff)
        self.assertIn('id="manualAircheckBtn"', console.get("/").content.decode())
